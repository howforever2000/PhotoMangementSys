// 内容扫描（AI 识别入库 + 照片智能搜索）相关类型
//
// 严格对应 Rust 侧 `src-tauri/src/db/content.rs` / `src-tauri/src/content.rs`
// 的结构体字段，保证前端 invoke 调用的参数与返回值类型安全。

import type { VisionResult } from "./photo";

/** Top3 单项 —— 对应 Rust `vision::VisionTopItem` */
export interface VisionTopItem {
  category: string;
  label: string;
  confidence: number;
}

/** GPU 加速可行性状态 —— 对应 Rust `vision::VcrGpuStatus` */
export interface VcrGpuStatus {
  /** 服务是否在运行 */
  running: boolean;
  /** 当前是否实际走 GPU 推理 */
  use_gpu: boolean;
  /** 当前选中提供方 */
  provider: string;
  /** 检测到的 GPU 提供方列表 */
  gpu: string[];
  /** 全部可用提供方 */
  available: string[];
  /** 批次安全上限 */
  batch_max: number;
  /** FEAT-051：是否被用户强制 CPU（开关初始状态） */
  forced_cpu: boolean;
  /** FEAT-053：各通道会话实测 provider（未加载通道不出现）；与 use_gpu（请求值）对照验证 */
  sessions?: Record<string, string[]>;
}

/** 内容扫描进度事件 —— 对应 Rust `content::ContentScanProgress` */
export interface ContentScanProgress {
  current: number;
  total: number;
  file_name: string;
}

/** 一次内容扫描报告 —— 对应 Rust `content::ScanReport` */
export interface ScanReport {
  /**
   * 该相册目录内的图片总数（**不是**本次处理数）
   *
   * ⚠️ BUG-2026-0922-008：增量模式下这个值曾经退化成「差集大小」，
   * 导致已入库相册全被显示成「共 0 张」。它现在的唯一含义是「相册有多大」，
   * 不随增量/全量模式变化。
   */
  total: number;
  /** 成功写入/更新的记录数 */
  written: number;
  /** 识别失败（未落库）数 */
  failed: number;
  /** 本次真正处理（进入识别/解码/写库）的张数 = 增量差集大小 */
  processed: number;
  /** 因已入库且文件未变化而跳过的张数（恒有 `total === processed + skipped`） */
  skipped: number;
}

/** 内容扫描命令返回值 —— 对应 Rust `content::ScanOutcome` */
export interface ScanOutcome {
  report: ScanReport;
  /** 本次识别的照片明细（复用 `vision` 结果展示） */
  results: VisionResult[];
}

/** 内容搜索命中 —— 对应 Rust `db::ContentSearchHit` */
export interface ContentSearchHit {
  id: number;
  /** 照片绝对路径 */
  path: string;
  /** 父目录绝对路径 */
  parent_dir: string;
  /** 归属相册 ID（可能为 null） */
  album_id: number | null;
  /** 归属相册名称（可能为 null） */
  album_name: string | null;
  /** 归属相册路径 */
  album_path: string | null;
  /** 聚合可搜索文本（大类+细类+label+人物标号） */
  content: string;
  category: string | null;
  sub_category: string | null;
  label: string | null;
  confidence: number | null;
  /** 人物标号，如 ["P001","P003"] */
  person_ids: string[];
  shoot_time: string | null;
  location: string | null;
  iso: string | null;
  aperture: string | null;
  shutter_speed: string | null;
  focal_length: string | null;
}

// ---- FEAT-026：组合扫描 + 读表 + 条件搜索 ----

/** 组合扫描统一展示行 —— 对应 Rust `content::UnifiedScanRow` */
export interface UnifiedScanRow {
  file_name: string;
  path: string;
  // EXIF
  iso: string | null;
  aperture: string | null;
  shutter_speed: string | null;
  focal_length: string | null;
  shoot_time: string | null;
  iso_num: number | null;
  focal_num: number | null;
  aperture_num: number | null;
  shutter_num: number | null;
  // 影调
  tone_type: string | null;
  avg_luma: number | null;
  // AI
  category: string | null;
  sub_category: string | null;
  label: string | null;
  confidence: number | null;
  top3: VisionTopItem[];
  person_ids: string[];
  person_count: number;
}

/** 组合扫描结果 —— 对应 Rust `content::CombinedScanOutcome` */
export interface CombinedScanOutcome {
  report: ScanReport;
  rows: UnifiedScanRow[];
}

/** 内容搜索过滤条件 —— 对应 Rust `content::ContentScanFilters` */
export interface ContentScanFilters {
  iso_min: number | null;
  iso_max: number | null;
  shutter_min: number | null;
  shutter_max: number | null;
  aperture_min: number | null;
  aperture_max: number | null;
  focal_min: number | null;
  focal_max: number | null;
  tone_type: string | null;
}

/** 相册内容读表行 —— 对应 Rust `db::AlbumContentRow` */
export interface AlbumContentRow {
  id: number;
  path: string;
  parent_dir: string;
  album_id: number | null;
  album_name: string | null;
  album_path: string | null;
  iso: string | null;
  aperture: string | null;
  shutter_speed: string | null;
  focal_length: string | null;
  shoot_time: string | null;
  /** FEAT-095：反查地名（省 / 市级）；无 GPS 或未命中为 null */
  location: string | null;
  /** FEAT-095：GPS 纬度（WGS84 十进制度） */
  lat: number | null;
  /** FEAT-095：GPS 经度（WGS84 十进制度） */
  lon: number | null;
  iso_num: number | null;
  focal_num: number | null;
  aperture_num: number | null;
  shutter_num: number | null;
  tone_type: string | null;
  avg_luma: number | null;
  content: string;
  category: string | null;
  sub_category: string | null;
  label: string | null;
  confidence: number | null;
  top3_json: string | null;
  person_ids: string[];
  person_count: number;
}

/** 批量设置地点 / 相册地点绑定结果 —— 对应 Rust `db::PhotoLocationBatchOutcome`（FEAT-280） */
export interface PhotoLocationBatchOutcome {
  /** 实际写入的照片数 */
  updated: number;
  /** 已有地点被跳过的照片数 */
  skipped: number;
  /** 尚无扫描记录的路径数（多选时可能出现） */
  missing: number;
  /** 归一化后的地点（「省 · 市」） */
  location: string | null;
}

/** 智能搜索结果行 —— 对应 Rust `db::SmartHit`（FEAT-034） */
export interface SmartHit {
  id: number;
  path: string;
  album_id: number | null;
  album_name: string | null;
  category: string | null;
  sub_category: string | null;
  label: string | null;
  location: string | null;
  shoot_time: string | null;
  tone_type: string | null;
  person_ids: string[];
  /** FEAT-SEM：语义命中余弦相似度（0~1）；纯关键词命中为 null（显示「AI 匹配」徽标用）
   *
   * FEAT-155 起与 `semantic_rel` 同值（语义已从「原始余弦」改为「本路相对相关度」），
   * 新代码请直接读 `semantic_rel` —— 两路余弦尺度本来不可比，原始余弦不再对外展示。
   */
  semantic_score: number | null;
  /** FEAT-155：本路**相对相关度**（0~1）=（余弦 − 本路中位余弦）/ 本路最大提升值
   *
   * 只在「同一路 + 同一条 query」内可比（榜首恒为 1.0）。徽标乘 100 展示。
   */
  semantic_rel: number | null;
  /** FEAT-155：相关度来自哪一路 —— `img`（图像塔）/ `desc`（描述塔），徽标据此标来源 */
  semantic_lane: "img" | "desc" | null;
}

/** FEAT-048：内容分类两级聚合行 —— 对应 Rust `db::CategoryGroupRow` */
export interface CategoryGroupRow {
  category: string;
  sub_category: string | null;
  count: number;
  /** 该大类封面（置信度最高的照片原图路径） */
  cover_path: string | null;
  /** 封面照片归属相册（get_photo_thumbs 复用真实相册缓存命名） */
  cover_album_id: number | null;
}

/** FEAT-049：地点聚合行 —— 对应 Rust `db::LocationGroupRow`（location null = 未记录地点组） */
export interface LocationGroupRow {
  location: string | null;
  count: number;
  cover_path: string | null;
  cover_album_id: number | null;
  /**
   * FEAT-103：该聚合组的**位置中心点**（组内所有带 GPS 照片的坐标均值）。
   * `null` 表示组内无一张照片带坐标——典型是「未记录地点」组，
   * 或只有地名没存坐标的老数据。地图据此决定要不要打点。
   */
  lat: number | null;
  lon: number | null;
}

/**
 * v5：语义模型档位候选项 —— 对应 model_registry.clip_models_info().models[]
 *
 * 与旧「分类模型」下拉同构（同样的下载/置灰/切换交互），只是换成了
 * Chinese-CLIP 档位：b16（fp16，512 维，默认）与 b16-fp32（可走 DirectML，快 2×）。
 * （L/14 档已实测否决下架，见 design/clip-accuracy-comparison.md）
 */
export interface VcrModelInfo {
  /** 档位标识：b16 / b16-fp32 */
  name: string;
  /** 中文说明（精度档位 + 推荐硬件） */
  label: string;
  accuracy: string;
  speed: string;
  /** 附加说明（模型体积 / 切换后需重建索引等） */
  note: string;
  /** 向量维度（512 / 768） */
  dim: number;
  /** 输入尺寸（224 / 336） */
  size: number;
  /** 模型体积（字节，UI 明示下载/切换成本；0 = 未知） */
  bytes: number;
  /**
   * P20：**磁盘实算**的双塔合计（clip_vision.onnx + clip_text.onnx）。
   *
   * 存在意义：让「档位体积」与「会话实测体积」能当场对账，不再各说各话。
   * 核实过的三个口径（fp32 档）：
   *   - `bytes`      = 753,665,706 B = 718.75 **MiB** = 753.7 **十进制 MB**
   *   - 磁盘双塔实算 = 753,903,279 B = 718.98 MiB = 753.9 MB —— 与 `bytes` **本来就是同一个量**
   *   - 会话实测     = clip_vision.onnx 单文件 345.2 MB（十进制）
   * 所以矛盾不在数值，而在：① label 里的「719MB」用的是 **MiB**，UI 算式
   * `bytes/1e6` 给的是 **十进制 MB（754）**，两个单位并排；② 会话只报**图塔单文件**，
   * 与档位的**双塔合计**不是同一个量（345 + 409 = 754 才对得上）。
   * 本字段统一用磁盘实算 + 十进制 MB，且 UI 改为把图塔/文本塔都列出来，两个问题同时消解。
   */
  bytes_disk?: number;
  /** 模型文件是否已下载（含仅整图、待自动拆分的情况） */
  downloaded: boolean;
  /** 拆分件是否已就绪（可直接使用） */
  ready: boolean;
  /** 是否为当前生效档位 */
  active: boolean;
}

/** FEAT-053：cls 会话实测事实 —— 「确实换了模型 / 确实在用 GPU」的铁证 */
export interface VcrSessionFacts {
  /** 会话实际由哪个模型文件构建 */
  file: string;
  /** 模型文件字节数 */
  file_size: number | null;
  /** ORT 会话实际绑定的 provider（非请求值） */
  providers: string[];
  input_name: string | null;
  input_shape: (number | string)[];
  input_type: string | null;
  /** GPU 建会话失败后是否回退了 CPU */
  cpu_fallback: boolean;
  /** v6：该会话实际绑定的 CPU 线程数（intra_op） */
  threads?: number | null;
}

/** v6：CPU 线程数现状 —— 对应 config.threads_info()（「⚙ 性能设置」展示） */
export interface VcrThreadsInfo {
  /** 当前生效线程数 */
  threads: number;
  /** 默认值（按物理核推测，夹在 4~8） */
  default: number;
  /** 物理核推测（逻辑核 ÷ 2） */
  physical_guess: number;
  /** 物理核数（服务端拓扑探测） */
  physical?: number;
  /** 混合核机器的 P 核 / E 核数（非混合核不返回） */
  p_cores?: number;
  e_cores?: number;
  hybrid?: boolean;
  /** 逻辑核数 */
  logical: number;
  min: number;
  max: number;
  /** 可选档位 */
  options: number[];
  /** 设置成功后服务端返回的生效值 */
  applied?: number;
}


/** v5：语义模型档位清单 */
export interface VcrModelsInfo {
  models: VcrModelInfo[];
  /** 当前生效档位标识 */
  current: string | null;
  /** CLIP 双塔会话是否已就绪（切换后台加载期间为 false，UI 据此提示加载中） */
  clip_ready?: boolean;
  /** FEAT-053：vision 塔会话实测事实（后台加载期间为 undefined） */
  loaded?: VcrSessionFacts;
  /** FEAT-053：text 塔会话实测事实 */
  loaded_text?: VcrSessionFacts;
}

/** 人脸模型档位单项（precise / light） */
export interface FaceTierInfo {
  /** 档位标识：precise（高精度） / light（轻量） */
  name: string;
  /** 中文说明（模型组合 + 推荐场景） */
  label: string;
  accuracy: string;
  speed: string;
  /** 附加说明（换档必须重建人物库等） */
  note: string;
  /** 检测模型文件名（det_10g / det_500m） */
  det: string;
  /** 识别模型文件名（w600k_r50 / w600k_mbf） */
  rec: string;
  /** 两个模型文件合计字节（缺失计 0，与 downloaded 同口径） */
  bytes: number;
  /** 两文件都在才可切换 */
  downloaded: boolean;
  /** 是否当前生效档 */
  active: boolean;
}

/** 人脸模型档位清单（宿主 get_face_tier_info 的返回） */
export interface FaceTiersInfo {
  models: FaceTierInfo[];
  current: string | null;
  /** 人脸通道是否已加载（切换后台加载期间为 false） */
  face_ready?: boolean;
  /** 人脸检测会话实测事实 */
  loaded?: VcrSessionFacts;
  /** 人脸识别会话实测事实 */
  loaded_rec?: VcrSessionFacts;
}

/** FEAT-053：固定张量测速结果 */
export interface VcrBenchmarkResult {
  channel: string;
  runs: number;
  warmup: number;
  input_shape: number[];
  /** 本次测速会话实际绑定的 provider */
  providers: string[];
  avg_ms: number;
  min_ms: number;
  max_ms: number;
  total_ms: number;
  throughput_per_s: number | null;
}

/** FEAT-052：模型下载状态 —— 对应 Rust `model_dl::ModelDlStatus` */
export interface ModelDlStatus {
  name: string;
  /** UI 展示名（FEAT-114） */
  label: string;
  /** UI 副标题：体积 / 用途 / 取舍 */
  note: string;
  file: string;
  /** 该模型需要的全部文件（相对模型目录） */
  files: string[];
  required: boolean;
  running: boolean;
  done: boolean;
  stage: string; // downloading | exporting | done | error | idle
  bytes: number;
  total: number;
  error: string | null;
}

/** FEAT-061：单源连通性自检结果（对应 Rust `model_dl::SourceProbe`） */
export interface ModelSourceProbe {
  url: string;
  host: string;
  builtin: boolean;
  ok: boolean;
  status: number;
  ms: number;
  error: string | null;
}

/** FEAT-061：下载源配置（内置模板 + 用户自定义模板） */
export interface ModelSourcesInfo {
  builtin: string[];
  custom: string[];
}

// ---------------------------------------------------------------------------
// v5 语义分类（Chinese-CLIP 关键词匹配）
// 对应 Rust `src-tauri/src/db/category.rs` / `src-tauri/src/category.rs`
// ---------------------------------------------------------------------------

/** 分类定义入参（新建/更新/预览共用） */
export interface CategoryInput {
  name: string;
  icon: string;
  /** 正向关键词（自然语言短语；命中取 max） */
  keywords: string[];
  /** 排除词（用于压制「热狗∈狗」这类误召回） */
  exclude_keywords: string[];
  /**
   * 匹配强度阈值 —— **内部净增益 rel（0.00~0.10，默认 0.03）**，不是 UI 数值。
   * UI 展示/编辑用 0~100 的「AI 匹配度」，换算见 `utils/matchScore`（rel × 1000，零迁移）。
   */
  threshold: number;
  sort_order: number;
  enabled: boolean;
}

/** 分类总览行（卡片） */
export interface CategoryOverview {
  id: number;
  name: string;
  icon: string;
  /** builtin（规则分类：人物/扫街/夜景/文档）| preset（内置预设）| user（用户自建） */
  source: string;
  /** builtin 规则键（portrait/street/night_scene/document），其余为空 */
  slug: string;
  threshold: number;
  enabled: boolean;
  keywords: string[];
  exclude_keywords: string[];
  count: number;
  cover_path: string | null;
  cover_album_id: number | null;
  cover_photo_hash: string | null;
}

/** 分类下的照片行（按语义强度降序） */
export interface CategoryPhoto {
  photo_hash: string;
  path: string;
  album_id: number | null;
  album_name: string | null;
  shoot_time: string | null;
  location: string | null;
  tone_type: string | null;
  person_ids: string[];
  category: string | null;
  sub_category: string | null;
  /** 语义匹配强度：内部净增益 rel（越大越像）；UI 用 relToMatch() 显示为 0~100 匹配度 */
  score: number;
  matched_keyword: string;
  category_id: number;
  category_name: string;
}

/** 预览样张 */
export interface CategoryPreviewSample {
  photo_hash: string;
  path: string;
  /** 归属相册（预览缩略图用；可能为 null） */
  album_id: number | null;
  score: number;
  matched_keyword: string;
}

/** 语义预览结果（改关键词/拖阈值实时看效果，不落库） */
export interface CategoryPreview {
  count: number;
  total: number;
  p50: number;
  p90: number;
  p99: number;
  max: number;
  samples: CategoryPreviewSample[];
  model: string;
}

/** 分类重建报告 */
export interface CategoryRebuildReport {
  categories: number;
  hits: number;
  ms: number;
  model: string;
  /** 参与匹配的照片数（当前档位下的向量数） */
  indexed: number;
  /** 索引为空 → 需先做一次「语义向量」扫描 */
  empty_index: boolean;
}

/** 语义索引覆盖统计（「已索引 N/M」+ 换档提醒） */
export interface CategoryIndexStats {
  /** 当前档位模型下的向量数（可参与匹配） */
  indexed: number;
  /** 其他档位留下的向量数（换档后需重建索引） */
  stale: number;
  /** 已入库照片总数 */
  known: number;
  model: string;
  /** 语义分类数（不含 builtin 规则分类） */
  semantic_categories: number;
}


/**
 * FEAT-136：加速分配 —— 一张「通道 → 设备」表
 *
 * 为什么要表而不是一个开关：GPU（DirectML）与 NPU（OpenVINO）是**两个独立引擎**，
 * 能同时开工且不争资源；但各通道最优设备不同（det/ocr/face_rec → NPU，
 * det_10g 这类大分辨率小通道的检测 → GPU/CPU，NPU 上慢 7 倍）。
 */
export type AccelDevice = "CPU" | "GPU" | "NPU";

/** 对应 Rust `vision::vcr_accel` → 服务端 GET /accel */
export interface VcrAccel {
  /** 分配表是否生效（false = 全部走 CPU） */
  enabled: boolean;
  /** 'auto' 未表态、按硬件推荐（默认）· 'on' 用户显式开 · 'off' 用户显式关 */
  mode: "auto" | "on" | "off";
  /** 请求分配：通道 → 设备（服务端事实之上的“请求值”） */
  channels: Partial<Record<string, AccelDevice>>;
  /** 'env' | 'file' | 'default' */
  source: string;
  /** 服务端推荐分配（一键加速用） */
  defaults: Partial<Record<string, AccelDevice>>;
  /** 实际生效设备（读会话绑定的 provider，不是请求值） */
  effective: Partial<Record<string, string>>;
  /** 各设备是否可用 */
  available: { NPU: boolean; GPU: boolean; CPU: boolean };
  /** OpenVINO 运行时（可选组件）状态 */
  ov: {
    installed: boolean;
    devices: string[];
    error: string;
    source: string;
  };
  /** 已编译通道 → 编译耗时（秒） */
  compiled: Partial<Record<string, number>>;
  /**
   * BUG-2026-1204-003：DirectML 绑定的**具体显卡**。
   *
   * 不传 device_id 时 DML 用 DXGI 适配器 0 —— 带核显的机器上就是核显，
   * 独显全程闲着。后端现在按「专用显存最大」自动选独显，这里把结果显示出来，
   * 让「勾了 GPU」能对账到「哪块 GPU」。
   */
  dml?: {
    device_id: number | null;
    adapter: string;
    reason: string;
    adapters: Array<{
      index: number;
      name: string;
      dedicated_video_mb: number;
      software: boolean;
    }>;
  };
  /** 设置页可选的下拉项（后端已滤掉 WARP 软件适配器） */
  dml_choices?: Array<{
    index: number;
    name: string;
    dedicated_video_mb: number;
    label: string;
  }>;
  /** 用户钉住的适配器序号；"" = 自动 */
  dml_pinned?: string;
}
