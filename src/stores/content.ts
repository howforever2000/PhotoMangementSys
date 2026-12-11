import { defineStore } from "pinia";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { getCurrentWindow } from "@tauri-apps/api/window";
import type { ClassifyProgress } from "../types/photo";
import { createInflightMap, singleFlight } from "../utils/singleFlight.ts";
import { useAlbumStore } from "./album";
import { useOverviewStore } from "./overview";
import type {
  AlbumContentRow,
  CategoryIndexStats,
  CategoryInput,
  CategoryOverview,
  CategoryPhoto,
  CategoryPreview,
  CategoryRebuildReport,
  CombinedScanOutcome,
  ContentScanFilters,
  ContentSearchHit,
  ModelDlStatus,
  ModelSourceProbe,
  ModelSourcesInfo,
  ScanOutcome,
  ScanReport,
  UnifiedScanRow,
  VcrAccel,
  AccelDevice,
  VcrModelsInfo,
  FaceTiersInfo,
  VcrBenchmarkResult,
  VcrThreadsInfo,
} from "../types/content";

// ---- 扫描调用方标识（BUG-2026-1027-006）----
//
// 后端 `scan_album_combined` 的入口日志会打出 `client=<tag>`。
// 三段含义：窗口 label（识别多开）/ 页面会话 id（识别整页重载）/ 调用点（识别哪条入口）。
// 没有它时，「同一相册扫了两遍」只能看到两条一模一样的请求，无法判断是谁发的。
const CLIENT_SESSION = Math.random().toString(36).slice(2, 8);

/**
 * 识别服务「状态类只读命令」的单飞表（BUG-2026-1211-003）
 *
 * 这些命令在 Rust 侧都会先走 `vision::ensure_service_ready`，共享一把
 * `ENSURE_LOCK`。设置面板挂载时 4~7 个分区同时请求，冷启动那 6.6s 全被
 * 记成「命令 SLOW」，日志刷屏却没有任何调用真的慢（服务本身 8ms）。
 *
 * 放在模块级而不是 state：它是纯请求协调设施，不需要响应式，
 * 也不该被 devtools 当成业务状态展示。
 */
const STATUS_INFLIGHT = createInflightMap();

/** 状态类命令统一走单飞：同键飞行中复用，settle 即清位 */
function statusCall<T>(key: string, run: () => Promise<T>): Promise<T> {
  return singleFlight(STATUS_INFLIGHT, key, run);
}

function clientTag(scene: string): string {
  let label = "main";
  try {
    label = getCurrentWindow().label || "main";
  } catch {
    /* 非 Tauri 环境（浏览器里调 UI）不阻塞 */
  }
  return `${label}/${scene}/${CLIENT_SESSION}`;
}

// ---- FEAT-038：全局照片扫描入库（跨相册批量，后台执行） ----

/** 全局扫描中单个相册的执行状态 */
export type GlobalScanItemStatus = "pending" | "running" | "done" | "failed" | "stopped";

/** 全局扫描任务里的一个相册条目（状态机：pending → running → done/failed；停止时 pending → stopped） */
export interface GlobalScanItem {
  albumId: number;
  albumName: string;
  status: GlobalScanItemStatus;
  /**
   * 该相册目录内的照片总数
   *
   * ⚠️ BUG-2026-0922-008：早期版本把「本次差集大小」填进来，
   * 增量模式下已入库相册全被渲染成「共 0 张」。现在它稳定表示「相册有多大」。
   */
  total: number;
  /** 成功写入/更新的记录数（入库张数） */
  written: number;
  /** 识别失败张数 */
  failed: number;
  /** 本次真正处理的张数（= 后端差集大小；增量模式下常远小于 total） */
  processed: number;
  /** 因已入库且未变化而跳过的张数 */
  skipped: number;
  /** 失败/异常信息 */
  error: string;
}

/** 全局照片扫描入库任务（单例：同一时刻只有一个全局扫描） */
export interface GlobalScanJob {
  running: boolean;
  /** 用户已请求停止：当前相册完成后不再继续下一个 */
  stopping: boolean;
  /**
   * 用户已请求暂停（FEAT-SCAN-2026-12）。
   *
   * 为什么在前端实现而不是加 Rust 命令：全局扫描本来就是**前端串行循环**
   * （`runGlobalScanLoop` 逐相册 invoke `scan_album_combined`），
   * 每个相册是一次独立的 IPC 调用。所以「在相册边界停下来」不需要打断
   * Rust 侧的循环，只需在循环里等一个信号 —— 若在单相册内部硬暂停，
   * 还得给 `scan_album_combined` 加一个可阻塞的检查点，改动面大且容易卡死 rayon。
   *
   * 语义：当前正在处理的相册会**跑完**，然后停在下一个相册之前。
   * 与「停止」的区别：停止会把剩余相册标成 stopped 并结束任务；
   * 暂停不改任何 item 状态，恢复后从断点继续。
   */
  paused: boolean;
  /** 勾选的扫描类型（basic / tone / ai） */
  types: string[];
  batch: number;
  /** 逐相册条目（扫描队列快照，含执行状态） */
  items: GlobalScanItem[];
  /** 正在扫描的 items 下标（空闲 -1） */
  currentIndex: number;
  /** 当前相册的照片级进度（来自 classify-progress 事件，仅 AI 类型有） */
  currentProgress: ClassifyProgress | null;
  error: string;
  /** 自增代次号：防止旧任务的收尾覆盖新任务状态 */
  scanId: number;
  /** 任务结束时间（ms，null=未结束/运行中） */
  finishedAt: number | null;
}

function emptyGlobalJob(): GlobalScanJob {
  return {
    running: false,
    stopping: false,
    paused: false,
    types: [],
    batch: 8,
    items: [],
    currentIndex: -1,
    currentProgress: null,
    error: "",
    scanId: 0,
    finishedAt: null,
  };
}

/** 组合扫描的单个后台任务状态（按相册隔离，键 = albumId） */
export interface CombinedScanJob {
  running: boolean;
  /** 勾选的扫描类型（basic / tone / ai） */
  types: string[];
  batch: number;
  error: string;
  report: ScanReport | null;
  rows: UnifiedScanRow[];
  /** AI 识别进度（来自 classify-progress 事件） */
  progress: ClassifyProgress | null;
  /** 自增代次号：防止旧扫描的收尾覆盖新扫描状态 */
  scanId: number;
}

function emptyJob(): CombinedScanJob {
  return {
    running: false,
    types: [],
    batch: 8,
    error: "",
    report: null,
    rows: [],
    progress: null,
    scanId: 0,
  };
}

// ------------------------------------------------------------------
// 扫描批次（每批 HTTP 张数）—— 持久化的单一来源
//
// 为什么放 store 而不是各扫描面板各持一个 ref：原来「批次」在相册扫描与
// 全局扫描两处各有一个下拉，值互不同步——用户改了一处，另一处还是 8。现在统一从这里读写，并把选择存 localStorage（跨会话保留）。
// 后端口径是 `batch_size.unwrap_or(8).clamp(4, 64)`；档位必须与
// `vcr_settings::calibrate_scan_batch` 的 LEVELS **完全一致** —— 否则实测可能
// 推荐出一个下拉里选不到的值（P23 上线前就是 8/16/32 vs 实测 4~64 错位）。
// ------------------------------------------------------------------
/** 扫描批次可选档（只在「⚙ 性能设置 → 高级选项」里改） */
export const BATCH_OPTIONS = [4, 8, 16, 32, 64];
const BATCH_STORAGE_KEY = "pm:scan-batch";

function loadScanBatch(): number {
  try {
    const n = Number(localStorage.getItem(BATCH_STORAGE_KEY));
    if (BATCH_OPTIONS.includes(n)) return n;
  } catch {
    /* localStorage 不可用（隐私模式等）→ 用默认值 */
  }
  return 8;
}

/**
 * 内容扫描与智能搜索状态 —— 对应 Rust `content` 服务层
 *
 * 前端对后端命令的 Service 封装：
 * - `scanAlbumContent`：对相册执行 AI 内容扫描并落库（复用相册详情的识别能力）
 * - `searchPhotoContent`：按关键词搜索照片内容（albumId 空 = 全局，非空 = 单相册内）
 */
export const useContentStore = defineStore("content", {
  state: () => ({
    /** 全局/单相册内容搜索结果 */
    hits: [] as ContentSearchHit[],
    /** 内容搜索加载状态 */
    isSearching: false,
    /** 内容扫描状态 */
    isScanning: false,
    /** 上次内容扫描报告 */
    lastReport: null as ScanOutcome | null,
    /** 组合扫描统一行（FEAT-026） */
    combinedRows: [] as UnifiedScanRow[],
    /** 读表统一行（FEAT-026） */
    albumContentRows: [] as AlbumContentRow[],
    /** 读表总条数 */
    albumContentTotal: 0 as number,
    /** 过滤搜索命中 */
    filterHits: [] as AlbumContentRow[],
    /** FEAT-136：加速分配（通道 → 设备；GPU 与 NPU 各有加速对象） */
    accel: null as VcrAccel | null,
    /** FEAT-051：分类模型候选清单 */
    vcrModels: null as VcrModelsInfo | null,
    /** 人脸模型档位清单（高精度 / 轻量，可在性能设置里切换并持久化） */
    faceTiers: null as FaceTiersInfo | null,
    /** FEAT-052：模型下载状态（由 model-dl-progress 事件 + list 拉取更新） */
    modelDownloads: [] as ModelDlStatus[],
    /** 组合扫描后台任务（键 = albumId；脱离组件存活，支持退出相册后后台继续） */
    combinedJobs: {} as Record<number, CombinedScanJob>,
    /** FEAT-038：全局照片扫描入库任务（单例；脱离组件存活，后台执行） */
    globalScanJob: emptyGlobalJob(),
    /** 当前接收 `classify-progress` 进度事件的相册（同一时刻只追踪一个活动扫描） */
    activeScanAlbum: null as number | null,
    /** 全局进度监听是否已就绪（只注册一次） */
    _progressReady: false,
    /** v5：语义分类总览（卡片数据，含计数与封面） */
    categories: [] as CategoryOverview[],
    /** v5：语义索引覆盖统计（「已索引 N/M」+ 换档提醒） */
    categoryStats: null as CategoryIndexStats | null,
    /** v5：最近一次分类重建报告（前端提示用） */
    lastCategoryRebuild: null as CategoryRebuildReport | null,
    /** v6：CPU 线程数现状（性能设置展示/调整） */
    vcrThreads: null as VcrThreadsInfo | null,
    /** 扫描批次（每批 HTTP 张数，默认 8）；单一来源，两个扫描面板共用 */
    scanBatch: loadScanBatch(),
  }),

  actions: {
    /** 对相册执行 AI 内容扫描并落库（二次扫描按哈希覆盖更新） */
    async scanAlbumContent(albumId: number, batchSize = 8): Promise<ScanOutcome> {
      this.isScanning = true;
      try {
        this.lastReport = await invoke<ScanOutcome>("scan_album_content", {
          albumId,
          batchSize,
        });
        return this.lastReport;
      } finally {
        this.isScanning = false;
      }
    },

    /** 设置扫描批次（仅 8/16/32 三档，与后端 clamp(4,64) 兼容），写入 localStorage */
    setScanBatch(n: number): void {
      this.scanBatch = BATCH_OPTIONS.includes(n) ? n : 8;
      try {
        localStorage.setItem(BATCH_STORAGE_KEY, String(this.scanBatch));
      } catch {
        /* 持久化失败不影响本次使用 */
      }
    },

    /** FEAT-136：加速分配现状（每通道 → 设备 + 实际生效） */
    async fetchAccel(): Promise<VcrAccel> {
      this.accel = await statusCall("get_vcr_accel", () => invoke<VcrAccel>("get_vcr_accel"));
      return this.accel;
    },

    /**
     * FEAT-136：写入加速分配（channels 省略 = 用服务端推荐分配）。
     *
     * ⚠️ 返回值是**请求已接受**：四条通道在后台重建（NPU 首次编译可达秒级），
     * 想知道“真的生效没”必须再 `fetchAccel()` 看 `effective`。
     */
    async setAccel(enabled: boolean, channels?: Partial<Record<string, AccelDevice>>): Promise<VcrAccel> {
      this.accel = await invoke<VcrAccel>("set_vcr_accel", {
        enabled,
        channels: enabled && channels ? channels : null,
      });
      return this.accel;
    },

    /**
     * BUG-2026-1204-003：钉住 DirectML 用哪块显卡（null = 自动按显存挑独显）。
     *
     * 与 setAccel 同为「请求已接受」语义：服务端清会话后台重建，
     * 想确认真的绑上了要再 fetchAccel() 看 dml.device_id。
     */
    async setDmlDevice(deviceId: number | null): Promise<VcrAccel> {
      this.accel = await invoke<VcrAccel>("set_vcr_dml_device", { deviceId });
      return this.accel;
    },

    /** FEAT-051：分类模型候选清单 */
    async fetchVcrModels(): Promise<VcrModelsInfo> {
      this.vcrModels = await statusCall("list_vcr_models", () =>
        invoke<VcrModelsInfo>("list_vcr_models"),
      );
      return this.vcrModels;
    },

    /** FEAT-051：切换分类模型（未下载/未知名称会抛服务端错误信息） */
    async setVcrModel(model: string): Promise<VcrModelsInfo> {
      this.vcrModels = await invoke<VcrModelsInfo>("set_vcr_model", { model });
      return this.vcrModels;
    },

    /** 人脸模型档位清单（是否已下载 / 当前生效 / 会话实测） */
    async fetchFaceTiers(): Promise<FaceTiersInfo> {
      this.faceTiers = await statusCall("get_face_tier_info", () =>
        invoke<FaceTiersInfo>("get_face_tier_info"),
      );
      return this.faceTiers;
    },

    /** 切换人脸模型档位（服务端持久化到 models/current_face.json，重启后仍生效） */
    async setFaceTier(tier: string): Promise<FaceTiersInfo> {
      this.faceTiers = await invoke<FaceTiersInfo>("set_face_tier", { tier });
      return this.faceTiers;
    },

    /** FEAT-053：固定张量测速（CPU/GPU 真实加速比对比，可能耗时数秒） */
    async benchmarkVcr(runs = 10, warmup = 2, channel = "det"): Promise<VcrBenchmarkResult> {
      return await invoke<VcrBenchmarkResult>("benchmark_vcr", { runs, warmup, channel });
    },

    // ------------------------------------------------------------------
    // v6 CPU 线程数（适配不同硬件：可调 + 对比测速）
    // ------------------------------------------------------------------
    /** 线程数现状（当前/默认/物理核/可选档） */
    async fetchVcrThreads(): Promise<VcrThreadsInfo> {
      this.vcrThreads = await statusCall("get_vcr_threads", () =>
        invoke<VcrThreadsInfo>("get_vcr_threads"),
      );
      return this.vcrThreads;
    },

    /** 设置线程数（服务端会后台重建会话；越界由服务端夹紧） */
    async setVcrThreads(threads: number): Promise<VcrThreadsInfo> {
      this.vcrThreads = await invoke<VcrThreadsInfo>("set_vcr_threads", { threads });
      return this.vcrThreads;
    },

    
    // ------------------------------------------------------------------
    // v5 语义分类
    // ------------------------------------------------------------------
    /** 分类总览（首次调用会自动补齐系统分类与内置预设） */
    async listCategories(): Promise<CategoryOverview[]> {
      this.categories = await invoke<CategoryOverview[]>("list_categories");
      return this.categories;
    },

    /** 新建 / 更新分类（保存后后端会自动重建该分类命中，返回最新行） */
    async saveCategory(id: number | null, input: CategoryInput): Promise<CategoryOverview> {
      const row = await invoke<CategoryOverview>("save_category", { id, input });
      const i = this.categories.findIndex((c) => c.id === row.id);
      if (i >= 0) this.categories.splice(i, 1, row);
      else this.categories.push(row);
      return row;
    },

    /** 删除分类（系统规则分类不可删） */
    async deleteCategory(id: number): Promise<boolean> {
      const ok = await invoke<boolean>("delete_category", { id });
      if (ok) this.categories = this.categories.filter((c) => c.id !== id);
      return ok;
    },

    /** 语义预览（实时看命中数与样张，不落库） */
    async previewCategory(input: CategoryInput): Promise<CategoryPreview> {
      return await invoke<CategoryPreview>("preview_category", { input });
    },

    /** 重建分类命中（id 省略 = 全部重建） */
    async rebuildCategories(id?: number): Promise<CategoryRebuildReport> {
      const rep = await invoke<CategoryRebuildReport>("rebuild_categories", { id: id ?? null });
      this.lastCategoryRebuild = rep;
      /* FEAT-112：分类重算会改变「内容分类 / 已归类张数」，概览缓存失效 */
      useOverviewStore().invalidate();
      return rep;
    },

    /** 某分类下的照片（按语义强度降序） */
    async listCategoryPhotos(id: number, limit?: number): Promise<CategoryPhoto[]> {
      return await invoke<CategoryPhoto[]>("list_category_photos", { id, limit: limit ?? null });
    },

    /** 语义索引覆盖统计 */
    async categoryIndexStats(): Promise<CategoryIndexStats> {
      this.categoryStats = await invoke<CategoryIndexStats>("category_index_stats");
      return this.categoryStats;
    },

    /** FEAT-052：模型下载状态列表（含未启动 idle） */
    async listModelDownloads(): Promise<ModelDlStatus[]> {
      // 先把进度监听挂上：设置页 / 创意工坊的「本地模型」面板不一定先经过扫描页，
      // 少了这一步就只剩点击瞬间的快照，进度条不会动（BUG-2026-1112-006）。
      this.ensureProgressListener();
      this.modelDownloads = await invoke<ModelDlStatus[]>("list_model_downloads");
      return this.modelDownloads;
    },

    /** FEAT-052：开始下载模型（后台执行） */
    async startModelDownload(name: string): Promise<void> {
      await invoke<void>("start_model_download", { name });
      await this.listModelDownloads();
    },

    /** FEAT-052：取消模型下载 */
    async cancelModelDownload(name: string): Promise<void> {
      await invoke<void>("cancel_model_download", { name });
      await this.listModelDownloads();
    },

    /** FEAT-061：下载源自检（逐个镜像 Range 探测，返回 HTTP 状态与耗时） */
    async probeModelSources(name: string): Promise<ModelSourceProbe[]> {
      return await invoke<ModelSourceProbe[]>("probe_model_sources", { name });
    },

    /** FEAT-061：读取下载源配置（内置 + 自定义） */
    async getModelSources(): Promise<ModelSourcesInfo> {
      return await invoke<ModelSourcesInfo>("get_model_sources");
    },

    /** FEAT-061：保存自定义下载源（空数组 = 恢复默认内置源） */
    async setModelSources(sources: string[]): Promise<void> {
      await invoke<void>("set_model_sources", { sources });
    },

    /**
     * 按关键词搜索照片内容（智能搜索）
     * @param albumId 空 → 群相册/全局搜索；非空 → 单相册内部搜索
     */
    async searchPhotoContent(keyword: string, albumId?: number): Promise<ContentSearchHit[]> {
      this.isSearching = true;
      try {
        const res = await invoke<ContentSearchHit[]>("search_photo_content", {
          keyword,
          albumId: albumId ?? null,
        });
        this.hits = res;
        return res;
      } finally {
        this.isSearching = false;
      }
    },

    /**
     * FEAT-D：确保单张照片已扫描并落库（用于大图查看器点击原图时）。
     *
     * 行为：
     * - photo_content_scan 中已有 → 命中返回（零 IO）。
     * - 没有 → 后台调单张识别、EXIF + 哈希 → 落库。
     * - 失败返回 null（前端继续展示原图，不阻塞浏览）。
     *
     * 本接口在调用者（PhotoLightbox）中以 fire-and-forget 方式调用，
     * 不阻塞 lightbox 打开速度；扫描完成后再轻量更新一次 meta。
     */
    async ensurePhotoScanned(albumId: number, path: string): Promise<AlbumContentRow | null> {
      try {
        return await invoke<AlbumContentRow | null>("ensure_photo_scanned", { albumId, path });
      } catch {
        return null;
      }
    },

    /** 清空内容搜索结果 */
    clearHits() {
      this.hits = [];
    },

    // ---- FEAT-026：组合扫描 + 读表 + 条件搜索 ----

    /** 组合扫描（EXIF + 影调 + AI 可选组合） */
    async scanAlbumCombined(
      albumId: number,
      scanTypes: string[],
      batchSize = 8,
    ): Promise<CombinedScanOutcome> {
      this.isScanning = true;
      try {
        const outcome = await invoke<CombinedScanOutcome>("scan_album_combined", {
          albumId,
          scanTypes,
          batchSize,
          clientTag: clientTag("sync"),
        });
        this.combinedRows = outcome.rows;
        this.lastReport = { report: outcome.report, results: [] };
        /* FEAT-112：入库完成后概览统计（已入库/月度/人脸/GPS）全变了，失效缓存 */
        useOverviewStore().invalidate();
        return outcome;
      } finally {
        this.isScanning = false;
      }
    },

    /** 读表：分页读取单相册已扫描内容 */
    async readAlbumContent(
      albumId: number,
      page = 1,
      pageSize = 20,
    ): Promise<{ rows: AlbumContentRow[]; total: number }> {
      this.isSearching = true;
      try {
        const res: [AlbumContentRow[], number] = await invoke<
          [AlbumContentRow[], number]
        >("read_album_content", {
          albumId,
          page,
          pageSize,
        });
        this.albumContentRows = res[0];
        this.albumContentTotal = res[1];
        return { rows: res[0], total: res[1] };
      } finally {
        this.isSearching = false;
      }
    },

    /** 带过滤条件的内容搜索 */
    async searchPhotoContentWithFilters(
      keyword: string,
      albumId: number,
      filters: ContentScanFilters,
    ): Promise<AlbumContentRow[]> {
      this.isSearching = true;
      try {
        const res = await invoke<AlbumContentRow[]>("search_photo_content_with_filters", {
          keyword,
          albumId,
          filters,
        });
        this.filterHits = res;
        return res;
      } finally {
        this.isSearching = false;
      }
    },

    // ---- 组合扫描后台任务（FEAT-026 增强） ----

    /** 取某相册的组合扫描任务；不存在则初始化 */
    jobFor(albumId: number): CombinedScanJob {
      if (!this.combinedJobs[albumId]) {
        this.combinedJobs[albumId] = emptyJob();
      }
      return this.combinedJobs[albumId];
    },

    /** 全局注册一次 `classify-progress` 事件监听，路由到当前活动扫描任务 */
    ensureProgressListener() {
      if (this._progressReady) return;
      this._progressReady = true;
      // FEAT-SEM：语义向量扫描进度（embed-progress 与 classify-progress 同构，
      // 路由到同一活动任务槽位，进度条/停止语义完全复用）
      const routeProgress = (e: { payload: ClassifyProgress }) => {
        const albumId = this.activeScanAlbum;
        if (albumId == null) return;
        const job = this.combinedJobs[albumId];
        if (job) job.progress = e.payload;
        // FEAT-038：全局扫描也接收当前相册的照片级进度
        const g = this.globalScanJob;
        if (g.running && g.currentIndex >= 0 && g.items[g.currentIndex]?.albumId === albumId) {
          g.currentProgress = e.payload;
        }
      };
      listen<ClassifyProgress>("classify-progress", routeProgress).catch(() => {
        // 监听失败不阻塞；扫描仍能正常完成，仅无实时进度
      });
      listen<ClassifyProgress>("embed-progress", routeProgress).catch(() => {
        /* 监听失败不阻塞 */
      });
      // FEAT-052：模型下载进度实时更新（后台下载不阻塞 UI）
      listen<ModelDlStatus>("model-dl-progress", (e) => {
        const i = this.modelDownloads.findIndex((m) => m.name === e.payload.name);
        if (i >= 0) this.modelDownloads.splice(i, 1, e.payload);
        else this.modelDownloads.push(e.payload);
      }).catch(() => {
        /* 监听失败不阻塞 */
      });
    },

    /**
     * 后台启动组合扫描（EXIF + 影调 + AI 可选组合）
     *
     * 任务状态存于 store（脱离组件），即使退出相册页后端仍继续扫描、
     * 重新进入时能读到进度与结果。至少勾选一项即可扫描（支持单选项）。
     */
    async startCombinedScan(
      albumId: number,
      types: string[],
      batchSize = 8,
      overwrite = true,
    ): Promise<void> {
      const job = this.jobFor(albumId);
      if (job.running) return; // 已有任务进行中，忽略重复点击
      // FEAT-038：与全局扫描互斥（后端共享取消标记 + 单活动进度路由）
      if (this.globalScanJob.running) {
        job.error = "全局照片扫描进行中，请等待其完成或停止后再开始单相册扫描";
        return;
      }
      job.running = true;
      job.error = "";
      job.report = null;
      job.progress = null;
      job.types = [...types];
      job.batch = batchSize;
      job.scanId += 1;
      const myId = job.scanId;
      this.activeScanAlbum = albumId;
      this.ensureProgressListener();
      try {
        const outcome = await invoke<CombinedScanOutcome>("scan_album_combined", {
          albumId,
          scanTypes: types,
          batchSize,
          overwrite,
          clientTag: clientTag("single"),
        });
        // 若期间已发起新扫描，丢弃这次旧结果
        if (job.scanId !== myId) return;
        job.report = outcome.report;
        // 用扫描返回的统一行直接填充表格（含单选项场景）
        job.rows = outcome.rows;
      } catch (e) {
        if (job.scanId !== myId) return;
        job.error = `组合扫描失败：${e}`;
      } finally {
        if (job.scanId === myId) {
          job.running = false;
          if (this.activeScanAlbum === albumId) this.activeScanAlbum = null;
        }
      }
    },

    /**
     * 停止组合扫描：通知后端提前结束，并立即结束 UI 的“扫描中”状态。
     * 后端返回的部分结果仍会写入任务（显示已处理部分）。
     */
    async stopCombinedScan(albumId: number): Promise<void> {
      const job = this.jobFor(albumId);
      if (!job.running) return;
      try {
        await invoke("cancel_scan");
      } catch {
        // 忽略取消命令异常；后端任务仍会自行结束
      }
      // 递增代次：让仍在后台的 invoke 收尾不再改写状态
      job.scanId += 1;
      job.running = false;
    },

    /**
     * FEAT-037：对多个相册批量组合扫描入库（批量管理用）。
     *
     * 逐个相册串行调用 `startCombinedScan`（后端 scan_album_combined 是单相册命令，
     * 且共享同一取消标记 + 单 activeScanAlbum 进度路由，串行可避免并发冲突与进度混乱）。
     * 每个相册扫描在后台完成后返回，全部结束返回汇总。
     *
     * @param albumIds 选中的相册 id 列表
     * @param types 扫描类型（basic / tone / ai，默认三项全选）
     * @param batchSize 批次大小
     * @returns 已扫描相册数 / 失败信息
     */
    async scanAlbumsCombined(
      albumIds: number[],
      types: string[],
      batchSize = 8,
      overwrite = true,
      onProgress?: (done: number, total: number, currentAlbumId: number) => void,
    ): Promise<{ scanned: number; failed: { albumId: number; error: string }[] }> {
      const result = { scanned: 0, failed: [] as { albumId: number; error: string }[] };
      const total = albumIds.length;
      let done = 0;
      for (const albumId of albumIds) {
        const job = this.jobFor(albumId);
        onProgress?.(done, total, albumId);
        try {
          // 若该相册已有扫描任务在运行，跳过（避免 startCombinedScan 因 running 直接 return 被误判为成功）
          if (job.running) {
            result.failed.push({ albumId, error: "该相册已有扫描任务进行中，已跳过" });
          } else {
            // 串行等待该相册扫描完成（startCombinedScan 内部 await invoke）
            await this.startCombinedScan(albumId, types, batchSize, overwrite);
            if (job.error) {
              result.failed.push({ albumId, error: job.error });
            } else {
              result.scanned += 1;
            }
          }
        } catch (e) {
          result.failed.push({ albumId, error: String(e) });
        }
        done += 1;
        onProgress?.(done, total, albumId);
      }
      /* FEAT-112：整批扫描结束（无论部分失败）—— 已入库数/月度/人脸/GPS 都可能变了 */
      if (result.scanned > 0) useOverviewStore().invalidate();
      return result;
    },

    // ---- FEAT-038：全局照片扫描入库（跨相册批量，后台执行） ----

    /**
     * 启动全局照片扫描入库：同步校验 + 初始化队列后立即返回，
     * 扫描循环在后台执行（fire-and-forget，脱离组件存活）。
     *
     * 串行逐相册调用后端 `scan_album_combined`
     * （与相册管理中的组合扫描同一后端命令，复用 EXIF / 影调 / AI 识别能力）。
     * - 与单相册组合扫描互斥（共享后端取消标记与进度路由）
     * - 每个相册完成后刷新相册列表（更新「已入库」徽标）
     *
     * @returns 校验与启动是否成功（false 时原因见 `globalScanJob.error`）
     */
    beginGlobalScan(
      entries: { id: number; name: string }[],
      types: string[],
      batchSize = 8,
      overwrite = true,
    ): boolean {
      const job = this.globalScanJob;
      if (job.running) {
        job.error = "全局扫描已在进行中";
        return false;
      }
      if (!entries.length) {
        job.error = "请至少勾选一个相册";
        return false;
      }
      if (!types.length) {
        job.error = "请至少勾选一项扫描类型";
        return false;
      }
      // 与单相册组合扫描互斥：后端共享取消标记 + 单活动进度路由
      const runningSingle = Object.values(this.combinedJobs).some((j) => j.running);
      if (runningSingle) {
        job.error = "有单相册扫描任务进行中，请等待其完成或停止后再开始全局扫描";
        return false;
      }
      job.running = true;
      job.stopping = false;
      job.paused = false;
      job.error = "";
      job.types = [...types];
      job.batch = batchSize;
      job.items = entries.map((e) => ({
        albumId: e.id,
        albumName: e.name,
        status: "pending" as GlobalScanItemStatus,
        total: 0,
        written: 0,
        failed: 0,
        processed: 0,
        skipped: 0,
        error: "",
      }));
      job.currentIndex = -1;
      job.currentProgress = null;
      job.finishedAt = null;
      job.scanId += 1;
      this.ensureProgressListener();
      // 后台执行扫描循环：不 await，任务独立于组件生命周期存活
      const myId = job.scanId;
      void this.runGlobalScanLoop(myId, [...types], batchSize, overwrite);
      return true;
    },

    /** 全局扫描后台循环：串行逐相册扫描（由 beginGlobalScan 启动） */
    async runGlobalScanLoop(
      myId: number,
      types: string[],
      batchSize: number,
      overwrite = true,
    ): Promise<void> {
      const job = this.globalScanJob;
      const albumStore = useAlbumStore();
      try {
        for (let i = 0; i < job.items.length; i++) {
          if (job.scanId !== myId) return; // 已被重置/新任务接管
          // 用户请求停止：剩余相册标记「已停止」并结束
          if (job.stopping) {
            for (let k = i; k < job.items.length; k++) {
              if (job.items[k].status === "pending") job.items[k].status = "stopped";
            }
            break;
          }
          /* 暂停：停在**相册边界**（上一个相册已跑完，下一个尚未开始）。
             这里必须用 await 轮询而不是直接 return：return 会把运行中的任务
             当成已完成，而暂停要求“恢复后从断点继续”。
             100ms 轮询对一秒级的相册耗时完全够用，也不占 CPU。 */
          while (job.paused && !job.stopping && job.scanId === myId) {
            await new Promise((r) => setTimeout(r, 100));
          }
          if (job.scanId !== myId) return;
          if (job.stopping) {
            for (let k = i; k < job.items.length; k++) {
              if (job.items[k].status === "pending") job.items[k].status = "stopped";
            }
            break;
          }
          const item = job.items[i];
          item.status = "running";
          job.currentIndex = i;
          job.currentProgress = null;
          this.activeScanAlbum = item.albumId;
          try {
            const outcome = await invoke<CombinedScanOutcome>("scan_album_combined", {
              albumId: item.albumId,
              scanTypes: types,
              batchSize,
              overwrite,
              clientTag: clientTag("global"),
            });
            if (job.scanId !== myId) return;
            item.total = outcome.report.total;
            item.written = outcome.report.written;
            item.failed = outcome.report.failed;
            // 旧后端可能不带这两个字段（`#[serde(default)]` 只保证序列化侧可省略，
            // 反序列化仍以 Rust 结构体为准；这里用 `??` 兜底以防灰度不一致）
            item.processed = outcome.report.processed ?? 0;
            item.skipped = outcome.report.skipped ?? 0;
            item.status = "done";
          } catch (e) {
            if (job.scanId !== myId) return;
            item.status = "failed";
            item.error = String(e);
          }
          job.currentProgress = null;
          job.currentIndex = -1;
          this.activeScanAlbum = null;
          // 刷新相册列表，让「已入库」徽标与统计实时更新（失败不影响流程）
          albumStore.fetchAlbums().catch(() => {});
        }
        job.finishedAt = Date.now();
      } finally {
        if (job.scanId === myId) {
          job.running = false;
          job.stopping = false;
          job.currentIndex = -1;
          job.currentProgress = null;
          if (this.activeScanAlbum != null) this.activeScanAlbum = null;
        }
      }
    },

    /**
     * 暂停全局扫描（FEAT-SCAN-2026-12）
     *
     * 当前正在处理的相册会跑完（不打断进行中的 IPC），然后停在下一个相册之前。
     * 不修改任何 item 状态 —— 恢复后从断点继续，而不是把队列当成结束。
     */
    pauseGlobalScan(): void {
      const job = this.globalScanJob;
      if (!job.running || job.stopping || job.paused) return;
      job.paused = true;
    },

    /** 恢复全局扫描：循环里的 while(paused) 退出，继续下一个相册 */
    resumeGlobalScan(): void {
      const job = this.globalScanJob;
      if (!job.paused) return;
      job.paused = false;
    },

    /**
     * 停止全局扫描：通知后端取消当前相册的识别（部分结果仍会落库），
     * 当前相册收尾后不再继续剩余相册（标记为「已停止」）。
     */
    async stopGlobalScan(): Promise<void> {
      const job = this.globalScanJob;
      if (!job.running || job.stopping) return;
      /* 停止时把暂停一并解除：while(paused) 在等循环，只置 stopping 不置 paused=false
         会让循环卡在那个 while 里（因为退出条件是 paused && !stopping，其实能退出，
         但显式清掉更直观，也避免后续代码误读 paused 状态）。 */
      job.paused = false;
      job.stopping = true;
      try {
        await invoke("cancel_scan");
      } catch {
        // 忽略取消命令异常；当前相册完成后循环仍会按 stopping 结束
      }
    },

    /** 清空全局扫描记录（仅运行中禁用） */
    clearGlobalScan(): void {
      const job = this.globalScanJob;
      if (job.running) return;
      job.items = [];
      job.currentProgress = null;
      job.currentIndex = -1;
      job.error = "";
      job.finishedAt = null;
      job.paused = false;
      job.stopping = false;
    },
  },
});
