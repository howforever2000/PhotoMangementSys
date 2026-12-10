<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { convertFileSrc } from "@tauri-apps/api/core";
import { useAlbumStore } from "../stores/album";
import { trace } from "../utils/trace";

/**
 * AlbumCoverPicker —— 相册封面挑选器（FEAT-244）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么不是系统文件对话框
 * ──────────────────────────────────────────────────────────────────────────
 * 旧实现点「更换封面」弹的是 Windows 文件选择器：用户得自己回忆封面图在
 * 哪一层子目录、文件名是什么，而这一屏本来就有整本相册的照片。挑封面是
 * **在这本相册里挑一张**，不是"在磁盘上找一个文件" —— 所以直接给网格。
 *
 * 复用「人像预览」那套语言：弹层 + 缩略图网格 + 滚动到底自动加下一批
 * （人像预览页 pg-detail-grid / PhotoGrid pg-scroll 都是这个形态）。
 *
 * 缩略图走 get_photo_thumbs 指纹缓存（与相册网格同一份 256px JPEG），
 * 分批 48 张取，滚动才加，不一次性压后端。
 *
 * 不 Teleport：本组件必须落在 `.pg` 令牌作用域里才能拿到 --ink/--line 等
 * 一套值；弹层本身 position: fixed，不需要 Teleport 也能盖住视口。
 * ══════════════════════════════════════════════════════════════════════════ */

const props = defineProps<{
  albumId: number;
  /** 当前封面，用于打「当前封面」角标 */
  currentCover?: string | null;
}>();
const emit = defineEmits<{ close: []; pick: [path: string] }>();

const albumStore = useAlbumStore();
const paths = ref<string[]>([]);
const loading = ref(true);
const loadError = ref("");
const thumbMap = ref<Record<string, string>>({});
const visibleCount = ref(120);
const PAGE = 120;

const shown = computed(() => paths.value.slice(0, visibleCount.value));
const hasMore = computed(() => paths.value.length > visibleCount.value);

function thumbSrc(p: string): string {
  return convertFileSrc(thumbMap.value[p]);
}
function fileName(p: string): string {
  const i = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
  return i >= 0 ? p.slice(i + 1) : p;
}

/** 只为需要渲染的那一批取缩略图（48 一批） */
async function loadThumbs(list: string[]) {
  const need = list.filter((p) => p && !thumbMap.value[p]);
  if (!need.length) return;
  for (let i = 0; i < need.length; i += 48) {
    const batch = need.slice(i, i + 48);
    try {
      const pairs = await albumStore.getPhotoThumbs(props.albumId, batch);
      for (const [path, thumb] of pairs) thumbMap.value[path] = thumb;
    } catch {
      /* 取不到就留占位格，不阻塞挑封面 */
    }
  }
}

const load = trace("coverPicker.load", async () => {
  loading.value = true;
  loadError.value = "";
  try {
    paths.value = await albumStore.listAlbumPhotos(props.albumId);
    console.log("[COVER-PICKER] photos=", paths.value.length);
    await loadThumbs(paths.value.slice(0, visibleCount.value));
  } catch (e) {
    loadError.value = String(e);
  } finally {
    loading.value = false;
  }
});

async function showMore() {
  const from = visibleCount.value;
  visibleCount.value += PAGE;
  await loadThumbs(paths.value.slice(from, visibleCount.value));
}

/** 滚动到距底 240px 时自动追加下一批 */
function onScroll(e: Event) {
  if (!hasMore.value) return;
  const el = e.target as HTMLElement;
  if (el.scrollTop + el.clientHeight > el.scrollHeight - 240) void showMore();
}

function onEsc(e: KeyboardEvent) {
  if (e.key === "Escape") emit("close");
}

onMounted(() => {
  void load();
  window.addEventListener("keydown", onEsc);
});
onBeforeUnmount(() => window.removeEventListener("keydown", onEsc));
</script>

<template>
  <div class="acp-mask" @click.self="emit('close')">
    <div class="acp-panel" role="dialog" aria-modal="true" aria-label="选择封面">
      <header class="acp-head">
        <h3 class="acp-title">选择封面</h3>
        <span class="acp-meta">
          {{ loading ? "正在读取…" : `共 ${paths.length} 张 · 点一张即可设为封面` }}
        </span>
        <span class="acp-sp" />
        <button class="acp-x" type="button" title="关闭（Esc）" @click="emit('close')">✕</button>
      </header>

      <div class="acp-body" @scroll.passive="onScroll">
        <div v-if="loading" class="acp-state">正在读取相册照片…</div>
        <div v-else-if="loadError" class="acp-state">读取失败：{{ loadError }}</div>
        <div v-else-if="!paths.length" class="acp-state">该相册暂无照片，无法挑选封面</div>

        <div v-else class="acp-grid">
          <button
            v-for="p in shown"
            :key="p"
            type="button"
            class="acp-cell"
            :class="{ 'is-current': p === currentCover }"
            :title="`设为封面：${fileName(p)}`"
            @click="emit('pick', p)"
          >
            <img v-if="thumbMap[p]" :src="thumbSrc(p)" loading="lazy" alt="" />
            <span v-else class="acp-ph" aria-hidden="true">🖼</span>
            <span v-if="p === currentCover" class="acp-cur">当前封面</span>
            <span class="acp-hint">设为封面</span>
          </button>
        </div>

        <div v-if="hasMore && !loading" class="acp-more">
          <button class="acp-more-btn" type="button" @click="showMore">
            加载更多（已显示 {{ shown.length }} / {{ paths.length }}）
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.acp-mask {
  position: fixed;
  inset: 0;
  z-index: var(--z-modal, 80);
  display: grid;
  place-items: center;
  padding: 24px;
  background: var(--overlay, rgba(17, 23, 27, 0.34));
  backdrop-filter: blur(3px);
  -webkit-backdrop-filter: blur(3px);
}
.acp-panel {
  display: flex;
  flex-direction: column;
  width: min(900px, 100%);
  max-height: min(84vh, 760px);
  border-radius: var(--r-xl, 24px);
  border: 1px solid var(--line-strong, rgba(0, 0, 0, 0.1));
  background: var(--surface-solid, #fbfcfc);
  box-shadow: var(--e3, 0 22px 50px rgba(0, 0, 0, 0.2)), var(--edge, inset 0 1px 0 #fff);
  color: var(--ink, #101418);
  overflow: hidden;
}
.acp-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding: 14px 18px 12px;
  border-bottom: 1px solid var(--line, rgba(0, 0, 0, 0.07));
}
.acp-title {
  margin: 0;
  font-size: 15px;
  font-weight: 680;
  letter-spacing: -0.012em;
  color: var(--ink, #101418);
}
.acp-meta {
  font-size: 11.5px;
  color: var(--ink-soft, #7e888c);
}
.acp-sp {
  flex: 1;
}
.acp-x {
  width: 28px;
  height: 28px;
  display: grid;
  place-items: center;
  border: 0;
  border-radius: var(--r-xs, 8px);
  background: transparent;
  color: var(--ink-muted, #596368);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}
.acp-x:hover {
  color: var(--ink, #101418);
  background: var(--hover-bg, rgba(0, 0, 0, 0.045));
}

.acp-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 14px 18px 18px;
  overscroll-behavior: contain;
}
.acp-state {
  padding: 44px 12px;
  text-align: center;
  font-size: 12.5px;
  color: var(--ink-muted, #596368);
}

.acp-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(108px, 1fr));
  gap: 8px;
}
.acp-cell {
  position: relative;
  aspect-ratio: 1 / 1;
  padding: 0;
  border: 0;
  border-radius: var(--r-xs, 8px);
  overflow: hidden;
  background: var(--groove-bg, rgba(120, 130, 150, 0.1));
  box-shadow: var(--e1, 0 1px 2px rgba(0, 0, 0, 0.08)), inset 0 0 0 1px var(--line, rgba(0, 0, 0, 0.06));
  cursor: pointer;
  transition: box-shadow var(--dur-2) var(--ease-out), transform var(--dur-2) var(--ease-out);
}
.acp-cell:hover {
  box-shadow: var(--e2, 0 4px 14px rgba(0, 0, 0, 0.12)), inset 0 0 0 1px var(--line-strong, rgba(0, 0, 0, 0.12));
}
.acp-cell:active {
  transform: scale(0.985);
}
.acp-cell:focus-visible {
  outline: 2px solid var(--focus, rgba(35, 109, 233, 0.8));
  outline-offset: 2px;
}
.acp-cell img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.acp-ph {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  font-size: 20px;
  color: var(--ink-faint, #99a2a5);
}
/* 当前封面：青柠一圈（选中语义，与网格选中一致） */
.acp-cell.is-current {
  box-shadow: 0 0 0 2px var(--lime, #82dd2d), 0 0 0 5px var(--lime-soft, rgba(130, 221, 45, 0.14)),
    var(--e2, 0 4px 14px rgba(0, 0, 0, 0.12));
}
.acp-cur {
  position: absolute;
  left: 5px;
  top: 5px;
  height: 17px;
  padding: 0 6px;
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  font-size: 9.5px;
  font-weight: 640;
  color: var(--dark-surface, #0c0e10);
  background: var(--lime, #82dd2d);
}
.acp-hint {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 16px 0 6px;
  font-size: 10.5px;
  text-align: center;
  color: var(--plate-ink, #fff);
  background: linear-gradient(transparent, var(--plate-bg, rgba(0, 0, 0, 0.72)) 55%);
  opacity: 0;
  transition: opacity var(--dur-2) var(--ease-out);
}
.acp-cell:hover .acp-hint {
  opacity: 1;
}

.acp-more {
  display: flex;
  justify-content: center;
  padding: 14px 0 4px;
}
.acp-more-btn {
  height: 30px;
  padding: 0 14px;
  border-radius: var(--r-xs, 8px);
  border: 1px solid var(--line-strong, rgba(0, 0, 0, 0.12));
  background: transparent;
  color: var(--ink-muted, #596368);
  font: inherit;
  font-size: 11.5px;
  cursor: pointer;
}
.acp-more-btn:hover {
  color: var(--ink, #101418);
  background: var(--hover-bg, rgba(0, 0, 0, 0.045));
}
</style>
