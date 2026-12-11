<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { getCurrentWindow } from "@tauri-apps/api/window";
import PhotoLightbox from "../components/PhotoLightbox.vue";

/**
 * 原图查看小组件（FEAT-250）
 *
 * 由资源管理器右键菜单「用栖影查看原图」拉起，**只显示一张照片**，不挂 router、
 * 不碰数据库、不拉起识别服务。照片路径由后端两路给出：
 *
 *  1. 挂载时 `photo_widget_take_path` 主动取（窗口刚建好时事件可能已经错过）；
 *  2. 窗口已存在时后端发 `photo-widget-open` 事件换图（同一时刻只留一个窗口）。
 *
 * 与主程序的关系：若主程序在跑，小窗就开在主程序进程里（不新起进程）；主程序没跑
 * 才由独立的看图进程承载。两种情况下这个组件的行为完全一样。
 */

/** 与 image_viewer.rs 的 WIDGET_EVENT 常量必须一致 */
const WIDGET_EVENT = "photo-widget-open";

/** 单张照片（PhotoLightbox 的 photos 数组只有一个元素） */
const photos = ref<{ path: string }[]>([]);
const loading = ref(true);
const error = ref("");

function applyPath(path: string) {
  error.value = "";
  photos.value = [{ path }];
  loading.value = false;
}

async function takeInitialPath() {
  try {
    const path = await invoke<string | null>("photo_widget_take_path");
    if (path) {
      applyPath(path);
      return;
    }
    error.value = "没有收到要查看的照片路径。请从资源管理器右键照片，选择「用栖影查看原图」。";
  } catch (e) {
    error.value = String(e);
  } finally {
    loading.value = false;
  }
}

let unlisten: UnlistenFn | null = null;

onMounted(async () => {
  await takeInitialPath();
  // 窗口已存在时后端换图走事件；拿不到也不影响首张显示
  try {
    unlisten = await listen<string>(WIDGET_EVENT, (e) => {
      if (typeof e.payload === "string" && e.payload) applyPath(e.payload);
    });
  } catch {
    /* 事件不可用（能力未授权）时退化为「一次性看图」，不打扰用户 */
  }
});

onBeforeUnmount(() => {
  unlisten?.();
});

/** 关闭：只关这个窗口，不动主程序 */
function closeWidget() {
  void getCurrentWindow().close();
}
</script>

<template>
  <div class="pw-root">
    <div v-if="loading" class="pw-hint">正在加载…</div>
    <div v-else-if="error" class="pw-hint pw-hint--error" role="alert">
      <strong>无法显示这张照片</strong>
      <span>{{ error }}</span>
    </div>
    <PhotoLightbox
      v-else-if="photos.length"
      :photos="photos"
      :index="0"
      minimal
      @close="closeWidget"
    />
  </div>
</template>

<style scoped>
/*
 * 小组件根容器：**铺满整个系统窗口**（原生标题栏在外，这里只管客户区）。
 * 背景与窗口创建时给原生层设的 #0c0e14 一致 —— 页面还没画出来时不会闪白。
 */
.pw-root {
  position: fixed;
  inset: 0;
  background: #0c0e14;
  overflow: hidden;
}

.pw-hint {
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 28px;
  color: #9aa3b5;
  font-size: 13px;
  line-height: 1.7;
  text-align: center;
}
.pw-hint--error {
  color: #ffb4b4;
}
.pw-hint strong {
  font-size: 14px;
  color: #eef1f7;
}
</style>
