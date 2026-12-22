<script setup lang="ts">
/**
 * 本地模型状态 / 下载（FEAT-163 / FEAT-164 / FEAT-165）
 *
 * 列出工具所需的大模型是否就绪；缺失时**在应用内直接下载**（复用扫描那套
 * `ModelDownloadRows`：多镜像、断点续传、进度、取消、一键补全），
 * 不再「打开浏览器 + 手动放进模型目录」。
 *
 * 两种用法（同一份列表，同一个下载器）：
 *   - 传 `ids`：只列这条链要用的模型（工具面板里的窄口径）；
 *   - 不传 `ids`：展开**创意工坊公共模型下载列表**（本机全部 `local-*` 模型），
 *     也就是「⚙ 模型设置 → 本地增强模型」那一页的内容。
 *
 * 两边 id 不是一套命名：Python 侧（`/local/models`）用 `real_esrgan_x4` / `face_parsing_r34`，
 * Rust 下载表（`model_dl`）用 `local-esrgan` / `local-faceparse` —— 映射集中在
 * `utils/modelCatalog.ts` 的 `PYTHON_MODEL_DOWNLOAD`，本组件与工作台的缺模型判定共用一份，
 * 不再各抄一遍。工具组件继续按 Python id 传参，互不感知对方命名。
 */
import { computed, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { useAiStudioStore } from "../../../stores/aiStudio";
import { downloadNamesOf } from "../../../utils/modelCatalog";
import ModelDownloadRows from "../../settings/ModelDownloadRows.vue";

const props = defineProps<{ ids?: string[] }>();
const store = useAiStudioStore();

/**
 * `undefined` = 不限（公共全量列表）；数组 = 本工具/本链要用的子集。
 * 空数组也给 `[]`（什么都不列），不能退化成 `undefined` 变成全量。
 */
const dlNames = computed<string[] | undefined>(() => {
  const ids = props.ids;
  if (ids === undefined) return undefined;
  return downloadNamesOf(ids);
});

const modelsDir = ref("");

async function openDir() {
  try {
    if (!modelsDir.value) modelsDir.value = (await store.localModels()).modelsDir;
    if (!modelsDir.value) return;
    await invoke("open_folder", { path: modelsDir.value });
  } catch {
    /* 静默：目录未知时不打断用户（下载入口本身就是最常用的路径） */
  }
}
</script>

<template>
  <div class="ai-panel">
    <div class="ai-row" style="justify-content: space-between">
      <label class="ai-label">本地模型管理</label>
      <button class="ai-ghost" type="button" @click="openDir">打开模型目录</button>
    </div>

    <ModelDownloadRows area="workshop" :only-names="dlNames" />

    <p class="ai-note ai-note-block" style="margin-top: 6px">
      下载完成后立即可用；断点续传与多镜像择优由应用内下载器负责，不需要手动解压或改名。
    </p>
  </div>
</template>
