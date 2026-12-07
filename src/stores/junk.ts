import { computed, ref, shallowRef } from "vue";
import { defineStore } from "pinia";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type { JunkHit, JunkReport, JunkRules, JunkRunOutcome, JunkRunProgress } from "../types/junk";
import { migrateLegacyRules } from "../types/junk";
import { useAlbumStore } from "./album";
import { trace } from "../utils/trace";

/**
 * 疑似废片识别（FEAT-237b）状态
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 一个动作，不再是两个
 * ──────────────────────────────────────────────────────────────────────────
 * 旧版是「判定」+「补指标」两个按钮：判定读库 60ms，补指标真跑模型两小时。
 * 现在统一成 `run()` —— 后端先按已有指标判一遍（立刻有结果），再按勾选规则
 * 补测缺的指标，边补边重判，命中数一路往上长。用户不需要理解「指标」。
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么进度监听放在 store 而不是组件
 * ──────────────────────────────────────────────────────────────────────────
 * 任务是**后台执行**的：用户切到别的分区 / 别的页面，组件卸载，任务照跑。
 * 如果把 `listen` 放进组件，卸载后进度就断了，回来只看到「判定中」却不知道
 * 到哪一步（这正是上一版「没有进度条」的观感来源之一）。放在 store 里，
 * Pinia 实例跨组件卸载存活，进度一直连续。
 *
 * 勾选语义：默认全勾（用户开废片清理就是要清），`deselected` 只记录**手动取消**
 * 的路径 —— 增量结果不断变长时，用户已经取消的不会被"变回来"。
 */

const RULES_KEY = "pms.junk.rules";

function loadRules(): JunkRules {
  const fallback: JunkRules = {
    blurry: true,
    too_dark: true,
    face_blurry: true,
    eyes_closed: false,
  };
  try {
    const raw = localStorage.getItem(RULES_KEY);
    if (!raw) return fallback;
    const parsed = migrateLegacyRules(JSON.parse(raw) as Record<string, unknown>);
    return {
      blurry: parsed.blurry ?? fallback.blurry,
      too_dark: parsed.too_dark ?? fallback.too_dark,
      face_blurry: parsed.face_blurry ?? fallback.face_blurry,
      eyes_closed: parsed.eyes_closed ?? fallback.eyes_closed,
    };
  } catch {
    return fallback;
  }
}

export const useJunkStore = defineStore("junk", () => {
  /* ---------------- 规则（跨会话记住） ---------------- */
  const rules = ref<JunkRules>(loadRules());

  /* ---------------- 运行态 ---------------- */
  /** 判定（含补测）进行中 */
  const running = ref(false);
  /** 停止请求已发出（后端在批边界收手） */
  const stopping = ref(false);
  /** judge / backfill / done */
  const stage = ref("");
  /** 两条腿合并进度 */
  const done = ref(0);
  const total = ref(0);
  const filled = ref(0);
  /** 影调 / 人脸两条腿的细分进度 */
  const toneDone = ref(0);
  const toneTotal = ref(0);
  const faceDone = ref(0);
  const faceTotal = ref(0);
  /** 后端给的一行进度文案 */
  const message = ref("");
  const error = ref("");
  /** 当前命中张数（补测中只动这个数，不动列表 —— 见 applyProgress 注释） */
  const hitTotal = ref(0);
  /** 后端算出的原始命中（删除后会被就地裁剪）
   *
   * **shallowRef 是必需的**（BUG-2026-1205-004）：命中两三千条时，`ref` 会把
   * 每条 hit 的每个字段都包成响应式代理（≈3 万个 getter/setter），赋值那一下
   * 就要几百毫秒，而且每次列表变动都重跑一遍 —— 用户看到的就是「点哪都没反应」。
   * 这里只需要「整个对象被替换」这一层响应性（代码里全是 `report.value = {...}`，
   * 从不原地改字段），shallowRef 语义完全够用。
   */
  const report = shallowRef<JunkReport | null>(null);
  /** 用户**手动取消**的路径（默认全勾，所以只记反选） */
  const deselected = ref<Set<string>>(new Set());
  /** 删除中（防重复点击） */
  const deleting = ref(false);
  const deleteDone = ref(0);
  const deleteTotal = ref(0);
  const deleteOk = ref(0);
  const deleteFailed = ref(0);
  const lastFailures = ref<string[]>([]);
  /** 缺指标照片数（挂载时先查一次，判定前也能给个数） */
  const missingCount = ref(0);

  /** 后台进度监听（跨组件卸载存活，直到本轮结束才解绑） */
  let unlisten: UnlistenFn | null = null;

  /* ---------------- 派生 ---------------- */

  const hits = computed<JunkHit[]>(() => report.value?.hits ?? []);
  /** 已勾选路径（= 命中 - 手动取消） */
  const selectedPaths = computed<string[]>(() =>
    hits.value.filter((h) => !deselected.value.has(h.path)).map((h) => h.path),
  );
  const selectedCount = computed(() => selectedPaths.value.length);
  const canDelete = computed(() => !deleting.value && selectedCount.value > 0);
  const anyRule = computed(
    () => rules.value.blurry || rules.value.too_dark || rules.value.face_blurry
      || rules.value.eyes_closed,
  );
  /** 进度百分比（总数未知时前端画不确定态） */
  const percent = computed(() => {
    if (total.value <= 0) return 0;
    return Math.min(100, Math.round((done.value / total.value) * 100));
  });

  function setRule(key: keyof JunkRules, v: boolean) {
    rules.value = { ...rules.value, [key]: v };
    localStorage.setItem(RULES_KEY, JSON.stringify(rules.value));
  }

  /** 把一条进度事件写进状态（事件与 invoke 结果共用一个入口，避免两套更新逻辑） */
  function applyProgress(p: JunkRunProgress) {
    stage.value = p.stage;
    done.value = p.done;
    total.value = p.total;
    filled.value = p.filled;
    toneDone.value = p.toneDone;
    toneTotal.value = p.toneTotal;
    faceDone.value = p.faceDone;
    faceTotal.value = p.faceTotal;
    message.value = p.message;
    hitTotal.value = p.hitsTotal ?? p.report?.total ?? hitTotal.value;
    // 列表**只在带 report 时**才换（首判 / 终判）。补测中的轻量进度全部走
    // hitTotal：原来每 2.5s 把两千多行 hits 整个换一遍，前端直接卡死。
    if (p.report) {
      report.value = p.report;
    }
  }

  /**
   * 开跑：判定 + 按需补测（一次点击，后台执行）。
   *
   * 返回最终结果（组件用它决定提示什么文案）。失败返回 null。
   */
  async function run() {
    if (running.value) return null;
    if (!anyRule.value) {
      error.value = "请至少勾选一条废片规则";
      return null;
    }
    error.value = "";
    lastFailures.value = [];
    report.value = null;
    hitTotal.value = 0;
    deselected.value = new Set();
    running.value = true;
    stopping.value = false;
    stage.value = "judge";
    done.value = 0;
    total.value = 0;
    filled.value = 0;
    toneDone.value = 0;
    toneTotal.value = 0;
    faceDone.value = 0;
    faceTotal.value = 0;
    message.value = "正在按当前规则判定…";
    try {
      unlisten = await listen<JunkRunProgress>("junk-run-progress", (ev) => {
        applyProgress(ev.payload);
      });
      const outcome = await invoke<JunkRunOutcome>("junk_run", {
        rules: {
          blurry: rules.value.blurry,
          tooDark: rules.value.too_dark,
          faceBlurry: rules.value.face_blurry,
          eyesClosed: rules.value.eyes_closed,
        },
      });
      report.value = outcome.report;
      hitTotal.value = outcome.report.total;
      filled.value = outcome.filled;
      await refreshMissingCount();
      return outcome;
    } catch (e) {
      error.value = String(e);
      return null;
    } finally {
      unlisten?.();
      unlisten = null;
      running.value = false;
      stopping.value = false;
    }
  }

  /** 停止本轮（后端在当前批次边界收手，已补上的指标保留并计入结果） */
  async function stop() {
    if (!running.value || stopping.value) return;
    stopping.value = true;
    message.value = "正在停止（当前批次完成后停止）…";
    try {
      await invoke("junk_run_cancel");
    } catch (e) {
      error.value = String(e);
      stopping.value = false;
    }
  }

  /* ---------------- 勾选操作 ---------------- */

  function isSelected(path: string): boolean {
    return !deselected.value.has(path);
  }

  function toggle(path: string) {
    const next = new Set(deselected.value);
    if (next.has(path)) next.delete(path);
    else next.add(path);
    deselected.value = next;
  }

  /** 全选：清空反选（= 命中全勾）。筛选场景下「可见集全选」由面板按可见路径补勾，
   *  语义仍是「反选集清空 + 把可见外也标上」——见 selectVisible。 */
  function selectAll() {
    deselected.value = new Set();
  }

  /** 筛选场景：把可见集之外的全部取消勾选（反选 = 全部命中 - 可见路径），
   *  可见集内保持默认全勾。传空集等价 selectAll。 */
  function selectVisible(visiblePaths: string[]) {
    const visible = new Set(visiblePaths);
    deselected.value = new Set(hits.value.filter((h) => !visible.has(h.path)).map((h) => h.path));
  }

  function clearSelection() {
    deselected.value = new Set(hits.value.map((h) => h.path));
  }

  /* ---------------- 删除（回收站 + 本地记录级联清除） ---------------- */

  /**
   * 把勾选照片移入系统回收站。
   *
   * 走既有 `delete_photos_to_trash`（分块并行 + delete-progress 事件），
   * 其级联清理已覆盖：缩略图缓存 / content 扫描记录 / persons 人脸 ——
   * 废片结果是内存派生（不落库），删除后只需从内存裁掉对应命中。
   */
  async function deleteSelectedToTrash() {
    if (!canDelete.value) return null;
    deleting.value = true;
    error.value = "";
    lastFailures.value = [];
    const paths = selectedPaths.value;
    deleteDone.value = 0;
    deleteTotal.value = paths.length;
    deleteOk.value = 0;
    deleteFailed.value = 0;
    let unlistenDelete: UnlistenFn | null = null;
    try {
      unlistenDelete = await listen<{ done: number; total: number; ok: number; failed: number }>(
        "delete-progress",
        (ev) => {
          const p = ev.payload;
          deleteDone.value = p.done;
          deleteTotal.value = p.total;
          deleteOk.value = p.ok;
          deleteFailed.value = p.failed;
        },
      );
      const outcome = await invoke<{ requested: number; deleted: number; failed: number; failed_paths: string[] }>(
        "delete_photos_to_trash",
        { paths },
      );
      lastFailures.value = outcome.failed_paths.slice(0, 50);
      // 只裁掉成功的（失败项保留可重试）
      const failed = new Set(outcome.failed_paths);
      const removed = new Set(paths.filter((p) => !failed.has(p)));
      applyRemoved(removed);
      deselected.value = new Set(
        hits.value.filter((h) => failed.has(h.path)).map((h) => h.path),
      );
      // 相册张数变了 → 刷新主页/相册墙读数
      try {
        await useAlbumStore().fetchAlbums();
      } catch {
        /* 读数刷新失败不影响删除结果 */
      }
      return outcome;
    } catch (e) {
      error.value = String(e);
      return null;
    } finally {
      unlistenDelete?.();
      deleting.value = false;
    }
  }

  /* ---------------- 其它 ---------------- */

  /** 查一次缺指标照片数（面板挂载时调；0 则不必在文案里提示） */
  async function refreshMissingCount() {
    try {
      missingCount.value = await invoke<number>("junk_missing_metrics_count");
    } catch {
      missingCount.value = 0;
    }
  }

  /** 把已删除的路径从命中里裁掉 */
  function applyRemoved(removed: Set<string>) {
    const r = report.value;
    if (!r) return;
    const nextHits = r.hits.filter((h) => !removed.has(h.path));
    report.value = { ...r, hits: nextHits, total: nextHits.length };
  }

  /** 清空结果 */
  function reset() {
    report.value = null;
    deselected.value = new Set();
    error.value = "";
    lastFailures.value = [];
    stage.value = "";
    done.value = 0;
    total.value = 0;
    filled.value = 0;
    toneDone.value = 0;
    toneTotal.value = 0;
    faceDone.value = 0;
    faceTotal.value = 0;
    message.value = "";
  }

  return {
    rules,
    setRule,
    running,
    stopping,
    stage,
    done,
    total,
    filled,
    percent,
    toneDone,
    toneTotal,
    faceDone,
    faceTotal,
    message,
    error,
    report,
    hitTotal,
    hits,
    deselected,
    selectedPaths,
    selectedCount,
    canDelete,
    anyRule,
    deleting,
    deleteDone,
    deleteTotal,
    deleteOk,
    deleteFailed,
    lastFailures,
    missingCount,
    isSelected,
    toggle,
    selectAll,
    selectVisible,
    clearSelection,
    refreshMissingCount,
    run: trace("junk.run", run),
    stop: trace("junk.stop", stop),
    deleteSelectedToTrash: trace("junk.deleteSelectedToTrash", deleteSelectedToTrash),
    reset,
  };
});
