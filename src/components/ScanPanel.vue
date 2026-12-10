<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { openPath } from "@tauri-apps/plugin-opener";
import { useContentStore } from "../stores/content";
import { trace } from "../utils/trace";
import { categoryLabel } from "../utils/categoryLabel";
import ConfirmDialog from "./ConfirmDialog.vue";
import PerfSettingsDialog from "./settings/PerfSettingsDialog.vue";
import ModelMissingDialog from "./settings/ModelMissingDialog.vue";
import PhotoLightbox from "./PhotoLightbox.vue";
import { SCAN_MODE_TITLE, SCAN_MODE_TIP } from "../utils/scanModeTip";
import { PERF_TIMEOUT, withTimeout } from "../utils/withTimeout";
import { useNotify } from "../composables/useNotify";

const props = defineProps<{
  albumId: number;
  /** FEAT-243：嵌入式模式 —— 外框 / 内距由父级工作窗提供（避免双容器） */
  flat?: boolean;
}>();
const contentStore = useContentStore();
const notify = useNotify();

// ===================== 组合扫描（FEAT-026，统一入口） =====================
const toneLabelMap: Record<string, string> = {
  "low-key": "低调", "mid-key": "中间调", "high-key": "高调",
  LowKey: "低调", MidKey: "中间调", HighKey: "高调",
};

// FEAT-SEM：语义向量默认勾选（其余三项保持原默认）
const comboScanTypes = ref<string[]>(["basic", "tone", "person", "semantic"]);
// 批次不再在面板上占一个下拉：它是「高级选项」里的一项（对识别腿无吞吐收益），
// 值统一存 Pinia（localStorage 持久化），与全局扫描共用同一份。
const comboBatch = computed(() => contentStore.scanBatch);
/** ⚙ 性能设置弹窗（与全局扫描共用同一实现） */
const perfOpen = ref(false);
// 任务状态来自全局 store（键 = albumId），脱离组件存活：
// 退出相册页后后端继续扫描，重新进入仍能看到进度与结果 → 支持后台工作
const job = computed(() => contentStore.jobFor(props.albumId));
const comboScanning = computed(() => job.value.running);
const comboError = computed(() => job.value.error);
const comboReport = computed(() => job.value.report);
const comboRows = computed(() => job.value.rows);
const comboProgress = computed(() => job.value.progress);

/* FEAT-114：人脸通道预检报「缺少模型文件」→ 直接弹下载窗，而不是只留一行红字。
   BUG-2026-1028-011：人物检测（yolov8n-det）也走这条 —— 它是主链路，缺了连人脸预检
   都到不了，报错文案里必带文件名，因此先认 det 再认 ocr。 */
const modelDialogOpen = ref(false);
const modelDialogReason = ref<"face" | "ocr" | "det">("face");
const modelMissingFiles = ref<string[]>([]);
let lastPromptKey = "";
const MODEL_MISSING_RE = /缺少模型文件|模型未下载|模型缺失|模型文件不完整|未找到模型/;

watch(comboError, (text) => {
  if (!text || !MODEL_MISSING_RE.test(text) || text === lastPromptKey) return;
  lastPromptKey = text;
  modelDialogReason.value = /yolov8n|人物检测/i.test(text)
    ? "det"
    : /paddleocr|ocr/i.test(text)
      ? "ocr"
      : "face";
  modelMissingFiles.value = [...new Set(text.match(/[\w.-]+\.onnx/gi) ?? [])];
  modelDialogOpen.value = true;
});

onMounted(() => {
  // 重新进入时恢复之前勾选的类型（若仍在扫描则不中断）
  if (job.value.types.length) comboScanTypes.value = [...job.value.types];
});

// 扫描结束后刷新 GPU 状态
watch(
  () => job.value.running,
  (now, prev) => {
    if (prev && !now && job.value.report) refreshAccel();
  },
);

// ---- 分页（读表与扫描内容共用，10/20/50 每页，默认 10） ----
const PAGE_SIZES = [10, 20, 50];
const pageSize = ref(10);
const currentPage = ref(1);

const pageCount = computed(() =>
  Math.max(1, Math.ceil(comboRows.value.length / pageSize.value)),
);
const pagedRows = computed(() => {
  const start = (currentPage.value - 1) * pageSize.value;
  return comboRows.value.slice(start, start + pageSize.value);
});

watch(pageSize, () => { currentPage.value = 1; });
watch(comboRows, () => {
  if (currentPage.value > pageCount.value) currentPage.value = pageCount.value;
});

function changePage(p: number) {
  currentPage.value = Math.min(Math.max(1, p), pageCount.value);
}

// ---- FEAT-SEM：扫描方式确认（覆盖 / 增量 / 取消） ----
const modeDialogVisible = ref(false);
function startScan() {
  if (comboScanTypes.value.length === 0) {
    job.value.error = "请至少勾选一项扫描类型（支持单选项）";
    return;
  }
  // 至少勾选一项即可扫描（单选项亦可）；先选扫描方式再启动
  modeDialogVisible.value = true;
}
function launchScan(overwrite: boolean) {
  modeDialogVisible.value = false;
  // 后台异步执行
  contentStore.startCombinedScan(props.albumId, comboScanTypes.value, comboBatch.value, overwrite);
}

function stopScan() {
  contentStore.stopCombinedScan(props.albumId);
}

// ---- 加速状态（只读展示；改状态请去 ⚙ 性能设置） ----
// 直接读 store：在弹窗里开/关加速后这里**立即**同步。
// FEAT-139：以前这里只看全局 GPU 开关，NPU 在干活也会显示「❌ CPU」——
// 现在直接读「加速分配」的实际生效结果（NPU n 条 · GPU m 条）。
const accelInfo = computed(() => contentStore.accel);
const accelText = computed(() => {
  const a = accelInfo.value;
  if (!a) return "";
  if (!a.enabled) return "加速已关闭 · 全部 CPU";
  const eff = a.effective ?? {};
  const npu = Object.values(eff).filter((v) => v === "NPU").length;
  const gpu = Object.values(eff).filter((v) => v === "GPU").length;
  if (!npu && !gpu) return "加速重建中…";
  return [npu ? `NPU ${npu} 条` : "", gpu ? `GPU ${gpu} 条` : ""].filter(Boolean).join(" + ");
});
const accelOn = computed(() => {
  const eff = accelInfo.value?.effective ?? {};
  return Object.values(eff).some((v) => v === "NPU" || v === "GPU");
});
async function refreshAccel() {
  try {
    // 带超时：避免后端未响应时水不返回（BUG-2026-0921-003）
    await withTimeout(contentStore.fetchAccel(), PERF_TIMEOUT.read, "get_vcr_accel");
  } catch {
    /* 拿不到就保持原值：不能把失败显示成「当前用 CPU」 */
  }
}

// ---- 读表：把已入库内容读出展示 ----
const readScanning = ref(false);
const readAlbumContent = trace("readAlbumContent", async () => {
  if (readScanning.value) return;
  readScanning.value = true;
  try {
    const { rows } = await contentStore.readAlbumContent(props.albumId, 1, 100000);
    job.value.rows = rows.map((r) => ({
      file_name: r.path.split("/").pop()?.split("\\").pop() ?? r.path,
      path: r.path,
      iso: r.iso, aperture: r.aperture, shutter_speed: r.shutter_speed,
      focal_length: r.focal_length, shoot_time: r.shoot_time,
      iso_num: r.iso_num, focal_num: r.focal_num,
      aperture_num: r.aperture_num, shutter_num: r.shutter_num,
      tone_type: r.tone_type, avg_luma: r.avg_luma,
      category: r.category, sub_category: r.sub_category,
      label: r.label, confidence: r.confidence,
      top3: [] as { category: string; label: string; confidence: number }[],
      person_ids: r.person_ids, person_count: r.person_count,
    }));
    currentPage.value = 1;
  } catch (e) {
    job.value.error = `读表失败：${e}`;
  } finally {
    readScanning.value = false;
  }
});

/** FEAT-243：点文件名 = 用**软件内**大图查看器看原图。
 *  旧实现 openPath 会拉起系统看图器 —— 那条路上看不到 EXIF / 分类 / 影调，
 *  也没法左右翻页逐张对比，而这正是扫描结果表要核对的四样东西。
 *  照片列表取全部扫描结果（不只当前页），左右翻页可跨页。
 *  路径不在结果里时（理论不该发生）退回系统打开，不当成失败。 */
const lightboxIndex = ref(-1);
const lightboxPhotos = computed(() =>
  comboRows.value.map((r) => ({ path: r.path, albumId: props.albumId })),
);

const openImage = trace("openImage", (path: string) => {
  const i = comboRows.value.findIndex((r) => r.path === path);
  if (i < 0) {
    void openPath(path).catch((e) => notify.error("无法打开图片", `${path}\n${e}`));
    return;
  }
  lightboxIndex.value = i;
});
</script>

<template>
  <!-- ============ 组合扫描（FEAT-026，统一 EXIF / 影调 / AI 入口，可折叠） ============ -->
  <section class="scan-area combo-area glass-surface" :class="{ 'is-flat': flat }">
    <div class="scan-toolbar">
      <div class="combo-title-wrap">
        <p class="scan-sub">勾选扫描类型（可多选，至少一项即可），一次完成 EXIF / 影调 / 人物·文档识别；结果同时写入内容库，可用于智能搜索与语义分类。扫描在后台执行，退出相册页不中断，可随时点击「停止」结束</p>
      </div>
      <div class="combo-actions">
        <button class="btn btn-primary" :disabled="comboScanning" @click="startScan">
          {{ comboScanning ? "扫描中…" : "开始组合扫描" }}
        </button>
        <button v-if="comboScanning" class="btn btn-danger" @click="stopScan">
          停止
        </button>
        <button class="btn btn-ghost" :disabled="readScanning" @click="readAlbumContent" title="把已扫描入库的内容读出到表格展示">
          {{ readScanning ? "读取中…" : "📖 读表" }}
        </button>
      </div>
    </div>

    <!-- 折叠由外层 CollapseSection 统一负责 -->
    <div>
      <div class="combo-controls">
        <div class="combo-checks">
          <label class="combo-check" :class="{ active: comboScanTypes.includes('basic') }">
            <input type="checkbox" value="basic" v-model="comboScanTypes" />
            <span class="combo-check-label">EXIF 基础</span>
            <span class="combo-check-desc">ISO / 焦段 / 光圈 / 快门</span>
          </label>
          <label class="combo-check" :class="{ active: comboScanTypes.includes('tone') }">
            <input type="checkbox" value="tone" v-model="comboScanTypes" />
            <span class="combo-check-label">影调分析</span>
            <span class="combo-check-desc">低调 / 中间调 / 高调</span>
          </label>
          <label class="combo-check" :class="{ active: comboScanTypes.includes('person') }">
            <input type="checkbox" value="person" v-model="comboScanTypes" />
            <span class="combo-check-label">人物 · 文档识别</span>
            <span class="combo-check-desc">人脸标号 / 夜景 / 文档（分类已改语义）</span>
          </label>
          <label class="combo-check" :class="{ active: comboScanTypes.includes('semantic') }">
            <input type="checkbox" value="semantic" v-model="comboScanTypes" />
            <span class="combo-check-label">语义向量</span>
            <span class="combo-check-desc">自然语言搜图 · 需 CLIP 模型</span>
          </label>
        </div>
        <div class="combo-meta">
          <button class="btn btn-ghost" title="加速 / 语义模型 / 人脸模型" @click="perfOpen = true">
            ⚙ 性能设置
          </button>
          <div v-if="accelText" class="gpu-info" :class="{ ok: accelOn }">
            {{ accelText }}
          </div>
        </div>
      </div>

      <p v-if="comboError" class="scan-error">{{ comboError }}</p>

      <!-- AI 识别实时进度 -->
      <div v-if="comboScanning && comboProgress && comboProgress.total > 0" class="combo-progress">
        <div class="progress-track"><div class="progress-fill" :style="{ width: (comboProgress.current / comboProgress.total) * 100 + '%' }"></div></div>
        <p class="progress-text">{{ comboProgress.current }} / {{ comboProgress.total }} 张（成功 {{ comboProgress.done }} · 失败 {{ comboProgress.failed }}）</p>
      </div>

      <div v-if="!comboScanning && !comboRows.length && !comboError" class="scan-empty"><p>请勾选扫描类型后点击「开始组合扫描」（至少一项即可）</p></div>
      <div v-if="comboScanning && !comboRows.length" class="scan-empty"><p class="scan-loading">⏳ 正在扫描… 请稍候{{ comboProgress && comboProgress.total > 0 ? `（${comboProgress.current}/${comboProgress.total}）` : "" }}</p></div>

      <div v-if="comboRows.length" class="scan-table-wrap">
        <div class="scan-toolbar" style="padding:10px 14px 0;border:none">
          <p class="scan-sub">{{ comboReport ? "✅ 已写入内容库 " + comboReport.written + "/" + comboReport.total + " 张" : "✅ 扫描完成" }}</p>
          <div class="scan-actions" style="display:flex;gap:8px;flex-wrap:wrap">
            <button class="btn btn-primary" :disabled="comboScanning" @click="startScan">{{ comboScanning ? "扫描中…" : "重新扫描" }}</button>
            <button v-if="comboScanning" class="btn btn-danger" @click="stopScan">停止</button>
          </div>
        </div>
        <table class="scan-table combo-table">
          <thead><tr><th class="col-idx">#</th><th>照片名字</th><th>ISO</th><th>焦段</th><th>光圈</th><th>快门</th><th>影调</th><th>AI 类别</th><th>细类</th></tr></thead>
          <tbody>
            <tr v-for="(r, i) in pagedRows" :key="r.path">
              <td class="col-idx">{{ (currentPage - 1) * pageSize + i + 1 }}</td>
              <td class="col-name" :title="r.path"><span class="img-name-link" @click="openImage(r.path)">{{ r.file_name }}</span></td>
              <td>{{ r.iso ?? r.iso_num != null ? "ISO " + r.iso_num : "—" }}</td>
              <td>{{ r.focal_length ?? r.focal_num != null ? r.focal_num + "mm" : "—" }}</td>
              <td>{{ r.aperture ?? r.aperture_num != null ? "f/" + r.aperture_num : "—" }}</td>
              <td>{{ r.shutter_speed ?? (r.shutter_num ? (1 / r.shutter_num).toFixed(1) + "s" : "—") }}</td>
              <td><span v-if="r.tone_type" class="tone-badge tone-" :class="r.tone_type">{{ toneLabelMap[r.tone_type] || r.tone_type }}</span><span v-else>—</span></td>
              <td>{{ r.category ? categoryLabel(r.category) : "—" }}</td>
              <td>{{ r.label ?? "—" }}</td>
            </tr>
          </tbody>
        </table>
        <!-- 分页 -->
        <div class="vision-pager">
          <label class="pager-size">每页<select v-model="pageSize"><option v-for="s in PAGE_SIZES" :key="s" :value="s">{{ s }}</option></select>条</label>
          <div class="pager-nav">
            <button class="btn-mini" :disabled="currentPage <= 1" @click="changePage(currentPage - 1)">上一页</button>
            <span class="pager-info">第 {{ currentPage }} / {{ pageCount }} 页 · 共 {{ comboRows.length }} 张</span>
            <button class="btn-mini" :disabled="currentPage >= pageCount" @click="changePage(currentPage + 1)">下一页</button>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- FEAT-243：文件名 → 软件内大图查看器（可左右翻页浏览全部扫描结果） -->
  <PhotoLightbox
    v-if="lightboxIndex >= 0"
    :photos="lightboxPhotos"
    :index="lightboxIndex"
    @close="lightboxIndex = -1"
  />

  <!-- FEAT-SEM：扫描方式确认（覆盖 / 增量 / 取消） -->
  <ConfirmDialog
    :visible="modeDialogVisible"
    :title="SCAN_MODE_TITLE"
    :message="SCAN_MODE_TIP"
    confirm-text="覆盖扫描"
    neutral-text="增量扫描"
    cancel-text="取消"
    :danger="false"
    @confirm="launchScan(true)"
    @neutral="launchScan(false)"
    @cancel="modeDialogVisible = false"
  />

  <!-- ⚙ 性能设置 / 📦 模型管理（与全局扫描共用同一实现） -->
  <PerfSettingsDialog v-model="perfOpen" />

  <!-- FEAT-114：模型缺失 → 当场下载 -->
  <ModelMissingDialog
    :visible="modelDialogOpen"
    :reason="modelDialogReason"
    :missing-files="modelMissingFiles"
    @close="modelDialogOpen = false"
  />
</template>

<style scoped>
/* ---- 通用扫描区 ---- */
/* BUG-2026-0921-005：背景/灰字原先硬编码浅色值，深色模式下 var(--color-text)
   翻成浅色落在白底上，整版文字「隐身」。全部改为主题变量，随模式自适应。 */
.scan-area {
  border: 1px solid var(--color-border);
  border-radius: var(--radius-card);
  margin-bottom: 20px;
  background: var(--color-surface);
}

/* FEAT-243：嵌入左栏工作窗后不再自带边框 / 底色 / 玻璃模糊 */
.scan-area.is-flat {
  border: 0;
  border-radius: 0;
  margin-bottom: 0;
  background: none;
  box-shadow: none;
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
}

.scan-toolbar {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 14px 10px;
  flex-wrap: wrap;
}

.scan-title {
  font-size: 16px;
  font-weight: 600;
  margin: 0;
  color: var(--color-text);
}

.scan-sub {
  font-size: 12px;
  color: var(--color-text-2);
  margin: 4px 0 0 0;
  max-width: 640px;
  line-height: 1.5;
}

.combo-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.combo-title-wrap {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.combo-collapse {
  background: transparent;
  border: none;
  cursor: pointer;
  color: var(--color-text-3);
  padding: 2px;
  border-radius: 4px;
  margin-top: 2px;
  flex: none;
}

.combo-collapse:hover {
  background: var(--color-primary-soft, #eef1f6);
  color: var(--color-text);
}

.collapse-icon {
  width: 16px;
  height: 16px;
  display: block;
}

.scan-error {
  padding: 8px 14px;
  color: var(--color-danger);
  font-size: 13px;
  background: var(--color-danger-soft);
  margin: 0;
}

.scan-empty {
  padding: 24px 14px;
  text-align: center;
  color: var(--color-text-3);
  font-size: 13px;
}

.scan-loading {
  animation: pulse 1.5s ease-in-out infinite;
}

@keyframes pulse {
  0%, 100% { opacity: 0.5; }
  50% { opacity: 1; }
}

.scan-table-wrap {
  padding: 0 14px 14px;
}

.scan-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  margin-top: 8px;
}

.scan-table th {
  text-align: left;
  padding: 6px 8px;
  background: rgba(120, 130, 150, 0.08);
  border-bottom: 2px solid var(--color-border);
  font-weight: 600;
  color: var(--color-text);
  white-space: nowrap;
}

.scan-table td {
  padding: 5px 8px;
  border-bottom: 1px solid var(--color-border);
  vertical-align: middle;
  color: var(--color-text);
}

.scan-table tr:hover td {
  background: color-mix(in srgb, var(--color-primary) 6%, transparent);
}

.col-idx {
  width: 32px;
  text-align: center;
  color: var(--color-text-2);
}

.col-name {
  max-width: 200px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 图片名可点击 */
.img-name-link {
  color: var(--color-link);
  cursor: pointer;
  text-decoration: underline dotted;
}

.img-name-link:hover {
  color: var(--color-primary-hover);
}

/* ⚙ 性能设置弹窗（含批次选项，见 settings/PerfSettingsDialog.vue） */

/* 按钮（通用） */
.btn {
  padding: 8px 16px;
  border-radius: 8px;
  border: 1px solid #ddd;
  background: #fff;
  cursor: pointer;
  font-size: 14px;
  transition: all var(--dur-2);
}
.btn:hover { border-color: var(--color-link); color: var(--color-link); }
.btn:disabled { opacity: 0.6; cursor: not-allowed; }
.btn-primary { background: var(--color-primary); color: var(--color-on-primary); border-color: var(--color-primary); }
.btn-primary:hover { background: var(--color-primary-hover); color: #fff; }
.btn-danger { background: var(--color-danger); color: #fff; border-color: var(--color-danger); }
.btn-danger:hover { background: var(--color-danger-hover); color: #fff; }
.btn-ghost { background: transparent; color: var(--color-link); border-color: var(--color-link); }
.btn-ghost:hover { background: color-mix(in srgb, var(--color-primary) 8%, transparent); color: var(--color-primary-hover); }
.btn-mini { padding: 2px 6px; font-size: 11px; border: 1px solid var(--color-border); border-radius: 3px; background: var(--color-surface-2); color: inherit; cursor: pointer; }
.btn-mini:disabled { opacity: 0.5; cursor: not-allowed; }

/* ---- 组合扫描 ---- */
.combo-area { margin-bottom: 24px; }
.combo-controls { display: flex; flex-wrap: wrap; gap: 12px; padding: 12px 14px; background: var(--color-surface-2); border-radius: 6px; margin-bottom: 12px; }
.combo-checks { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; flex: 1; min-width: 0; }
.combo-check { display: inline-flex; align-items: center; gap: 6px; padding: 6px 10px; border: 1px solid var(--color-border); border-radius: 6px; cursor: pointer; transition: all var(--dur-2); }
.combo-check:hover { border-color: var(--color-link); background: var(--color-soft-accent); }
.combo-check.active { border-color: var(--color-link); background: var(--color-soft-accent); }
.combo-check input[type="checkbox"] { margin-right: 2px; }
.combo-check-label { font-weight: 500; font-size: 13px; }
.combo-check-desc { font-size: 11px; color: var(--color-text-3); }
.combo-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.gpu-info { font-size: 12px; color: var(--color-text-3); }
.gpu-info.ok { color: var(--color-ok); }
.combo-table th:nth-child(7), .combo-table td:nth-child(7) { width: 80px; }
.combo-table th:nth-child(8), .combo-table td:nth-child(8) { width: 120px; }
.combo-table th:nth-child(9), .combo-table td:nth-child(9) { width: 180px; }

/* 进度条 */
.combo-progress { padding: 8px 14px; }
.progress-track { height: 6px; background: var(--color-border); border-radius: 3px; overflow: hidden; }
.progress-fill { height: 100%; background: var(--color-link); transition: width var(--dur-3); border-radius: 3px; }
.progress-text { font-size: 11px; color: var(--color-text-3); margin: 4px 0 0; }

/* 影调徽标（组合表用） */
.tone-badge { display: inline-block; padding: 1px 6px; border-radius: 3px; font-size: 11px; }
.tone-badge.tone-low-key, .tone-badge.tone-low_key { background: #2a2a2a; color: #fff; }
.tone-badge.tone-mid-key, .tone-badge.tone-mid_key { background: #667085; color: #fff; }
.tone-badge.tone-high-key, .tone-badge.tone-high_key { background: #e5e7eb; color: #1f2328; }

/* 分页 */
.vision-pager { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 8px; flex-wrap: wrap; }
.pager-size { display: flex; align-items: center; gap: 4px; font-size: 12px; color: var(--color-text-3); }
.pager-size select { padding: 2px 4px; border: 1px solid var(--color-border); border-radius: 4px; font-size: 12px; background: var(--color-surface-2); color: inherit; }
.pager-nav { display: flex; align-items: center; gap: 6px; }
.pager-info { font-size: 12px; color: var(--color-text-3); }
</style>
