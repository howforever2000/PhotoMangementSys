/**
 * 工作台即时预览（FEAT-177）
 * ===================================================================
 * 改一个参数就想看效果，不能等整批跑完。这里把「参数 → 单张预览」封成一个组合式：
 *   - **防抖**：拖滑杆的过程中不发请求，停手 220ms 才发一次（否则一次拖拽几十个请求）；
 *   - **单飞（in-flight=1）**：同一时刻只允许一个预览请求在算。一旦发出就无法中止
 *     （IPC → HTTP → Python 侧一定会算完），所以「只丢结果」不够 —— 拖滑杆时
 *     每个 220ms 间隔都发一次，单次 300~800ms 会让在飞请求持续堆积，把两个作业
 *     worker 的 CPU 抢光。现在改成：在飞期间只记住「最新待发」，回来后再发那一个；
 *   - **缓存**：同一 (图 + 计划 + 参数) 命中缓存直接换图，来回拖动不重复算；
 *   - **只认最后一次**：请求序号对不上就丢弃，避免先发后到把新结果覆盖掉；
 *   - **失败不炸界面**：保留上一帧 + 记错误，让用户知道「预览没算出来」。
 *
 * 限制（写入产品口径，不只是实现细节）：
 *   - 只对**本机算子**的配方 / 步骤链开放；AI 模型模式逐张走云端计费，不做实时预览；
 *   - 预览长边默认 1280（够看清晰度，又快）；全量出片仍按原图尺寸。
 *     想看细节时可以在页面打开「原图分辨率」，请求侧就下发 `maxEdge = 0`
 *     （约定：0 = 不缩放，按原图尺寸算；Python 侧实现，前端不自己缩）。
 */
import { onUnmounted, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { trace } from "../utils/trace";
import { getLru, previewCacheKey, putLru, PREVIEW_CACHE_LIMIT } from "../utils/previewCache";
import { blobToDisplayUrl, dataUrlToBlob, revokeDisplayUrl } from "../utils/previewBlob";
import { previewSchedulePlan, requestedPreviewEdge, isDepthEffect, DRAFT_MS } from "../utils/previewSchedule";
import type { RunPlan } from "../types/ai";

export interface PreviewRequest {
  /** 原图绝对路径 */
  path: string;
  /** 配方引擎：配方 id + 覆盖参数（值域与 op_catalog 一致，含布尔/枚举） */
  recipeId?: string;
  paramsOverride?: Record<string, Record<string, number | string | boolean>>;
  /** 创意组合：显式计划（优先于 recipeId） */
  plan?: RunPlan;
  /** 预览长边：1280（默认）或 0（= 原图分辨率） */
  maxEdge?: number;
  /**
   * 请求后端额外「烘焙 3D LUT」：仅当计划是**纯点运算链**（auto_grade / local_vibrance）
   * 时生效，届时 `image` 返回**未施加点运算的基线图**，`lut` 携带可交给 GPU 的 LUT。
   * 用于本机算子模式下的 WebGL 即时调色（拖强度只改 uniform，不回后端）。
   */
  wantLut?: boolean;
  /**
   * 拼图素材表（FEAT-274）：托盘顺序即格子号（下标 = srcIndex）。
   * 仅创意组合里启用了「拼图」步时下发；其余链路不传（后端行为不变、缓存键不变）。
   */
  photoTable?: string[];
}

export interface PreviewResult {
  /** data:image/jpeg;base64,... */
  image: string;
  width: number;
  height: number;
  ms: number;
  /** 被摘掉的算子（云端步 / 模型未就绪） */
  dropped: string[];
  warnings: string[];
  /** `wantLut` 且计划可 LUT 化时：33³ LUT 的 base64（RGB，C 序 r 最快） */
  lut?: string;
  /** LUT 边长（33） */
  lutSize?: number;
  /** 该计划能否走 GPU LUT 通路（false = 含邻域/模型/颗粒，须回退后端 data URL） */
  lutEligible?: boolean;
}

/**
 * 归一化 `maxEdge`：只把「未传」当成默认 1280。
 * 必须用 `??` 而不是 `||` —— `maxEdge = 0` 是「按原图分辨率算」这个**有意义的值**，
 * `||` 会把 0 当假值悄悄改回 1280，开关看着有、请求里却永远是 1280。
 */
function maxEdgeOf(req: PreviewRequest): number {
  return requestedPreviewEdge(req.maxEdge, req.plan?.steps);
}

/**
 * 三档预览的调度决策（延迟/长边）见 `utils/previewSchedule.ts` 的 `previewSchedulePlan`：
 *   常态只排 1280 一档；用户开「原图分辨率」时排「640 草稿 → 1280 交互 → 停手补原图」三档。
 * 定时器本身仍在这里管理（需要与单飞 `pending` 协同）。
 */
/**
 * 缓存条数上限见 `utils/previewCache.PREVIEW_CACHE_LIMIT`（8 条）。
 * 每条曾是 1280px 的 JPEG data URL（约 340~600KB 字符串）——大字符串在 JS 堆上
 * 不可回收、连发时 GC 卡顿。现在**缓存只留 Blob**（二进制，约小 25% 且可被 GC），
 * 展示用短小的 objectURL；`src` 已是 objectURL（环境不支持时回退 dataURL）。
 *
 * 「原图分辨率」开启后单条会大很多（24MP 一张的 JPEG 可达数 MB），
 * 8 条同时存两档最多几十 MB。这里仍然保留 8 条：LRU 会自然把另一档挤出去，
 * 而且清空代价只是多算一次预览（本机免费）。
 */
const CACHE_LIMIT = PREVIEW_CACHE_LIMIT;

/** AOP 包装的预览请求（只包 invoke 本身：缓存命中不产生日志）。 */
const fetchPreview = trace(
  "工坊.即时预览",
  (req: PreviewRequest): Promise<PreviewResult> =>
    invoke<PreviewResult>("ai_preview", {
      path: req.path,
      recipeId: req.recipeId ?? null,
      paramsOverride: req.paramsOverride ?? null,
      plan: req.plan ?? null,
      maxEdge: maxEdgeOf(req),
      wantLut: req.wantLut ?? false,
      photoTable: req.photoTable ?? null,
    }),
);

function cacheKey(req: PreviewRequest): string {
  return previewCacheKey({
    path: req.path,
    recipeId: req.recipeId,
    // 缓存键带上归一化后的 maxEdge：1280 与原图分辨率是两张不同的图，
    // 不带就会来回切开关时直接命中另一档的旧图，看不出任何变化。
    maxEdge: maxEdgeOf(req),
    plan: req.plan,
    paramsOverride: req.paramsOverride,
    // 拼图素材表也进前端缓存键：托盘换了照片，拼出来的图不同（FEAT-274）
    photoTable: req.photoTable,
  });
}

export function useWorkbenchPreview() {
  /** 最近一次成功的预览图（objectURL；环境不支持时回退为 data URL）；null = 还没有 */
  const src = ref<string | null>(null);
  /**
   * 预览图宽度（px）。`src` 是 data URL，页面拿不到尺寸，所以在这里把后端回传的
   * `width` 带出来：页面底部要标「即时预览 · 2048px」这种真实尺寸。
   * 0 = 未知（刚 reset / 还没出图）。
   */
  const size = ref(0);
  const previewing = ref(false);
  const lastMs = ref(0);
  const dropped = ref<string[]>([]);
  const error = ref("");
  /** 最近一次可 LUT 化预览的 GPU 载荷（含基线图 + LUT）；null = 当前结果只能走后端图 */
  const lut = ref<{ baseImage: string; lutBase64: string; lutSize: number } | null>(null);

  const cache = new Map<string, Blob>();
  /** 与 `cache` 同键的宽度表：data URL 本身不带尺寸，命中缓存时靠它还原 `size` */
  const sizeCache = new Map<string, string>();
  let seq = 0;
  /** 草稿档定时器（640）；仅「原图分辨率」三档模式下存在 */
  let draftTimer: ReturnType<typeof setTimeout> | null = null;
  /** 交互档定时器（1280）；三档模式下还会有一个精细档定时器 */
  let tierTimer: ReturnType<typeof setTimeout> | null = null;
  /** 精细档定时器（原图分辨率）；仅用户开「原图分辨率」时存在 */
  let fullTimer: ReturnType<typeof setTimeout> | null = null;
  /** 当前在飞的请求数（恒 ≤1）；单飞是防止拖滑杆时 Python 端堆积的关键 */
  let inflight = false;
  /** 在飞期间最多记住「最新一条」待发请求，中间的全部丢弃 */
  let pending: PreviewRequest | null = null;

  function putCache(key: string, blob: Blob): void {
    putLru(cache, key, blob, CACHE_LIMIT);
  }

  function readCache(key: string): Blob | undefined {
    return getLru(cache, key);
  }

  /** 换掉当前展示的图：先撤掉旧 objectURL 再挂新的，避免大图 URL 泄漏。 */
  function setDisplayUrl(next: string | null): void {
    const prev = src.value;
    src.value = next;
    if (prev && prev !== next) revokeDisplayUrl(prev);
  }

  function readCacheSize(key: string): number {
    const v = getLru(sizeCache, key);
    return v == null ? 0 : Number(v) || 0;
  }

  /** 真正发请求的入口（已处理单飞与序号丢弃） */
  async function dispatch(req: PreviewRequest): Promise<void> {
    const key = cacheKey(req);
    const hit = readCache(key);
    if (hit) {
      // 缓存里是 Blob：命中时现做一个 objectURL（短句柄，不是几 MB 的 base64 串）
      setDisplayUrl(blobToDisplayUrl(hit, ""));
      // 尺寸随缓存条目一起落库：否则命中缓存后底部标注会回落到「即时预览」
      size.value = readCacheSize(key);
      previewing.value = false;
      dropped.value = [];
      error.value = "";
      lut.value = null; // 缓存只存了成图，没有 LUT 载荷 → 走 <img>
      return;
    }
    inflight = true;
    const mine = ++seq;
    previewing.value = true;
    error.value = "";
    try {
      const res = await fetchPreview(req);
      if (mine !== seq) return; // 已经有更新的请求，丢弃这次的旧结果
      size.value = Math.max(res.width, res.height);
      lastMs.value = res.ms;
      dropped.value = res.dropped ?? [];
      // 传输层 base64 → Blob：收到 dataURL 立刻转成二进制 Blob（约小 25%、可被 GC），
      // 展示用 objectURL，缓存也只留 Blob —— 大 base64 字符串不再在 JS 堆常驻。
      let blob: Blob | null = null;
      try {
        blob = dataUrlToBlob(res.image);
      } catch {
        blob = null; // 极端兜底：解析失败就退回直接用 dataURL
      }
      if (blob) {
        setDisplayUrl(blobToDisplayUrl(blob, res.image));
        // 未就绪的模型可能在下一次预览前下载完成，不能把缺步骤的图片当作成品缓存。
        if (!dropped.value.length) {
          putCache(key, blob);
          putLru(sizeCache, key, String(size.value), CACHE_LIMIT);
        }
      } else {
        setDisplayUrl(res.image);
      }
      // GPU 通路载荷：后端确认可 LUT 化并回传基线图 + LUT 时才挂上，否则清空走 <img>
      const baseImage = src.value ?? res.image;
      lut.value =
        res.lut && res.lutSize
          ? { baseImage, lutBase64: res.lut, lutSize: res.lutSize }
          : null;
    } catch (e) {
      if (mine !== seq) return;
      error.value = String(e);
    } finally {
      if (mine === seq) previewing.value = false;
      inflight = false;
      drain();
    }
  }

  /** 在飞结束后补发「最新待发」那一条（单飞队列的出队点） */
  function drain(): void {
    const next = pending;
    pending = null;
    if (next == null) return;
    void dispatch(next);
  }

  /** 立即请求一次（不走防抖），供「切换照片」这种明确动作使用 */
  async function run(req: PreviewRequest): Promise<void> {
    if (inflight && !cache.has(cacheKey(req))) {
      // 在飞：只保留最新一条，不排队、不叠加
      pending = req;
      return;
    }
    if (inflight) {
      // 新参数命中缓存后，不能再由旧请求或旧排队项把图片覆盖掉。
      seq += 1;
      pending = null;
    }
    await dispatch(req);
  }

  function clearTimers(): void {
    if (draftTimer) {
      clearTimeout(draftTimer);
      draftTimer = null;
    }
    if (tierTimer) {
      clearTimeout(tierTimer);
      tierTimer = null;
    }
    if (fullTimer) {
      clearTimeout(fullTimer);
      fullTimer = null;
    }
  }

  /** 防抖请求：参数变更时调它（双档：交互期出 1280，停手补原图） */
  function schedule(req: PreviewRequest): void {
    clearTimers();
    // 刚改参数就让上次的请求失效，防抖期间也不显示旧结果。
    seq += 1;
    pending = null;
    const plan = previewSchedulePlan(maxEdgeOf(req));
    // 草稿档（仅原图分辨率三档模式）：最快先出 640 快速反馈
    if (plan.draft) {
      draftTimer = setTimeout(() => {
        draftTimer = null;
        void run({ ...req, maxEdge: plan.draft!.maxEdge });
      }, plan.draft.delay);
    }
    tierTimer = setTimeout(() => {
      tierTimer = null;
      void run({ ...req, maxEdge: plan.tier.maxEdge });
    }, req.plan?.steps.some((s) => isDepthEffect(s.op)) ? DRAFT_MS : plan.tier.delay);
    if (plan.full) {
      // 停手后才补原图：持续拖动会不断重置本定时器，故拖动期间不出 24MP。
      fullTimer = setTimeout(() => {
        fullTimer = null;
        void run({ ...req, maxEdge: plan.full!.maxEdge });
      }, plan.full.delay);
    }
  }

  /** 清空当前预览（切方案 / 换图时用，避免拿旧图冒充新图） */
  function reset(): void {
    clearTimers();
    pending = null;
    seq += 1;
    setDisplayUrl(null);
    size.value = 0;
    previewing.value = false;
    dropped.value = [];
    error.value = "";
    lut.value = null;
  }

  // 页面卸载后防抖定时器仍会到点发请求（220ms 窗口），还会把 data URL 缓存留在
  // 闭包里；这里统一清掉，避免「离开工作台还在算预览」。
  onUnmounted(() => {
    reset();
    cache.clear();
    sizeCache.clear();
  });

  return { src, size, previewing, lastMs, dropped, error, lut, schedule, run, reset };
}

