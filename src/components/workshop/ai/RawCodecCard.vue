<script setup lang="ts">
/**
 * RAW 解码包（可选组件）—— 创意工坊里的安装入口
 *
 * 为什么不塞进 `ModelDownloadRows` 的公共列表就完事：
 * 那个列表是「本地增强模型」的大清单，一键补全会把所有缺失项一起拉
 * （ESRGAN 69MB / 人像解析 93MB…）。RAW 包是**可选件**，用户想装它时
 * 不该被迫连带下载三百多兆，所以给它一张自己的卡片：单个按钮、单个体积。
 *
 * 图片本身不在这里——它只是 `model_dl` 下载表里的一项（`local-raw-codec`），
 * 下载/校验/多镜像/断点续传/进度事件全部复用现有下载器，本组件只做展示与触发。
 *
 * 不装也能看图：相册靠 `raw_probe` 抽相机内嵌的 JPEG 预览（常驻 0 体积）。
 * 装了解码器才有去马赛克后的真像素（放大、导出、调色前级）。
 */
import { computed, onMounted, ref, watch } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { useContentStore } from "../../../stores/content";
import { useNotify } from "../../../composables/useNotify";

interface RawCodecStatus {
  installed: boolean;
  dir: string;
  exe: string;
  version: string | null;
}

/** 下载表里的注册名（与 `model_dl.rs` 的 `local-raw-codec` 一致） */
const NAME = "local-raw-codec";

const store = useContentStore();
const notify = useNotify();

const status = ref<RawCodecStatus | null>(null);

async function refresh() {
  try {
    status.value = await invoke<RawCodecStatus>("raw_codec_status");
  } catch {
    /* 状态查询失败不打断用户：行里仍能下载 */
  }
}

const row = computed(() => store.modelDownloads.find((d) => d.name === NAME) ?? null);
const installed = computed(() => !!status.value?.installed);
const running = computed(() => !!row.value?.running);
const failed = computed(() => row.value?.stage === "error");

const pct = computed(() => {
  const r = row.value;
  if (!r || !r.total) return 0;
  return Math.min(100, Math.round((r.bytes / r.total) * 100));
});

function fmtMB(bytes: number) {
  return `${(bytes / 1e6).toFixed(1)} MB`;
}

async function install() {
  try {
    await store.startModelDownload(NAME);
  } catch (e) {
    notify.error("启动 RAW 解码包下载失败", String(e));
  }
}

async function openDir() {
  const dir = status.value?.dir;
  if (!dir) return;
  try {
    await invoke("open_folder", { path: dir });
  } catch {
    /* 目录不存在时不打断（未安装时目录本来就可能没有） */
  }
}

onMounted(async () => {
  // 列表可能还没人拉过（面板直接展开时）—— 先拉一次，进度才有来源
  if (!store.modelDownloads.length) {
    await store.listModelDownloads().catch(() => undefined);
  }
  await refresh();
});

// 下完立刻刷新「已安装」（下载器只更新列表状态，安装位是另一处事实）
watch(
  () => row.value?.done,
  (done) => {
    if (done) void refresh();
  },
);
</script>

<template>
  <div class="ai-panel raw-codec">
    <div class="ai-row" style="justify-content: space-between">
      <label class="ai-label">RAW 解码包（可选）</label>
      <span class="raw-state" :class="{ ok: installed }">
        {{ installed ? `✓ 已安装${status?.version ? " · " + status.version : ""}` : "未安装" }}
      </span>
    </div>

    <p class="ai-note ai-note-block">
      约 1.5 MB · 装上后 SONY <code>.ARW</code> / Canon <code>.CR3</code> / Nikon <code>.NEF</code>
      能出真像素（去马赛克后的 sRGB），用于放大、导出与后续调色。
      <b>不装也能看图</b>——相册会读相机内嵌的预览图。
    </p>

    <div class="ai-row">
      <template v-if="running">
        <div class="raw-bar" role="progressbar" :aria-valuenow="pct">
          <div class="raw-fill" :style="{ width: pct + '%' }"></div>
        </div>
        <span class="raw-dim">
          {{ row?.stage === "exporting" ? "解包中…" : fmtMB(row?.bytes ?? 0) }}
        </span>
        <button class="btn btn-sm" type="button" @click="store.cancelModelDownload(NAME)">取消</button>
      </template>
      <template v-else-if="installed">
        <button class="ai-ghost" type="button" @click="openDir">打开组件目录</button>
      </template>
      <template v-else>
        <button class="btn btn-primary" type="button" @click="install">
          ⬇ 下载 RAW 解码包
        </button>
        <span v-if="failed" class="raw-err" :title="row?.error ?? ''">
          上次失败：{{ (row?.error ?? "").slice(0, 48) }}（可直接重试）
        </span>
      </template>
    </div>
  </div>
</template>

<style scoped>
.raw-codec {
  margin-top: 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm, 8px);
  padding: 10px;
  background: var(--color-surface-2);
}
.raw-state {
  font-size: 12px;
  color: var(--color-text-3);
}
.raw-state.ok {
  color: var(--color-success, #2e9e5b);
}
.raw-bar {
  flex: 1;
  min-width: 120px;
  height: 6px;
  border-radius: 999px;
  overflow: hidden;
  background: var(--color-neutral-soft);
}
.raw-fill {
  height: 100%;
  background: var(--color-accent, #4b8bf5);
  transition: width 0.2s ease;
}
.raw-dim {
  font-size: 11px;
  color: var(--color-text-3);
}
.raw-err {
  font-size: 11px;
  color: var(--color-danger, #c0392b);
}
code {
  font-size: 11px;
  padding: 0 3px;
  border-radius: 4px;
  background: var(--color-neutral-soft);
}
</style>
