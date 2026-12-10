<script setup lang="ts">
import { computed, ref, watch, onMounted } from "vue";
import { useRouter } from "vue-router";
import { invoke, convertFileSrc } from "@tauri-apps/api/core";
import { useAlbumStore } from "../stores/album";
import type { Album } from "../types/album";
import type { AlbumPersonBinding } from "../types/album";
import { trace } from "../utils/trace";
import { useNotify } from "../composables/useNotify";
import AlbumCoverPicker from "./AlbumCoverPicker.vue";

/**
 * AlbumMeta —— 相册身份横带（FEAT-243 重排版）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 版式：封面（完整显示，不裁切）+ 身份信息 + 右侧深色规格铭牌
 * ──────────────────────────────────────────────────────────────────────────
 * 与旧版的差别不只是排版：
 *   1. 封面用 object-fit: contain —— 旧版 200×150 的 cover 会把竖构图与超宽构图
 *      都裁掉两头，用户看不出这张照片到底长什么样。封面此刻是「这是哪本相册」
 *      的唯一视觉证据，宁可留边也不能裁。
 *   2. 点封面 = 用**软件内**大图查看器看原图（emit view-cover），不再是"点哪都
 *      去换封面"。换封面降级为一个明确的按钮，两个意图不再抢同一次点击。
 *   3. 地点 / 人物 / 标签从「一排灰块统计条」收成标题旁的可点标签 —— 它们属于
 *      相册身份，不是统计读数；读数交给下方读数带（唯一事实来源，不重复展示）。
 *
 * 编辑能力全部保留：名称、说明、地点（含自动识别）、绑定人物、标签。
 * ══════════════════════════════════════════════════════════════════════════ */

const props = defineProps<{ album: Album; settingCover: boolean }>();
const emit = defineEmits<{
  "update:album": [album: Album];
  delete: [];
}>();
const router = useRouter();
const store = useAlbumStore();
const notify = useNotify();

function fileUrl(path: string | null): string {
  return path ? convertFileSrc(path) : "";
}

/** 封面点击：直接进「相册预览」挑封面 —— 挑封面是「在这本相册里挑一张」，
 *  不是「在磁盘上找一个文件」，所以不再弹系统文件选择器（FEAT-244）。 */
function openCoverPicker() {
  coverPickerOpen.value = true;
}

const coverPickerOpen = ref(false);

/** 选中的照片 → 写封面 */
const applyCover = trace("applyCover", async (path: string) => {
  if (props.settingCover) return;
  try {
    const updated = await invoke<Album>("set_cover", {
      id: props.album.id,
      imagePath: path,
    });
    emit("update:album", updated);
    await store.fetchAlbums();
    coverPickerOpen.value = false;
    notify.success("封面设置成功");
  } catch (e) {
    notify.error("设置封面失败", String(e));
  }
});

/** 在系统文件管理器中打开相册文件夹 */
const openAlbumPath = trace("openAlbumPath", async (path: string) => {
  try {
    await invoke("open_folder", { path });
  } catch (e) {
    notify.error("无法打开文件夹", `${path}\n${e}`);
  }
});

/** 封面尺寸（FEAT-244）：176px 宽、等高拉伸。图用 object-fit: contain 完整显示，
 *  宁可留边也不裁两头 —— 封面此刻是「这是哪本相册」的唯一视觉证据。 */
function jumpToParentFolder() {
  const fid = props.album.folder_id;
  if (fid == null) return;
  router.push({ path: "/albums", query: { sort: "manual", folder: String(fid) } });
}

/* ---- 规格铭牌：只读参数，且不重复左侧读数带已经给出的数字 ---- */
function dirName(p: string): string {
  const parts = p.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : p;
}
function fmtDate(ts: number | null | undefined): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleDateString();
}
const specRows = computed(() => {
  const a = props.album;
  const scanned = a.scanned_photo_count > 0;
  return [
    { k: "目录", v: dirName(a.path || ""), cls: "" },
    { k: "首拍", v: a.shoot_time || "未知", cls: "" },
    { k: "创建", v: fmtDate(a.created_at), cls: "" },
    { k: "更新", v: fmtDate(a.updated_at), cls: "" },
    { k: "状态", v: scanned ? "已入库" : "未入库", cls: scanned ? "is-lime" : "" },
  ];
});

// ---- 名称编辑 ----
const editingName = ref(false);
const nameInput = ref("");
const savingName = ref(false);

function startEditName() {
  nameInput.value = props.album.name ?? "";
  editingName.value = true;
}

const saveName = trace("saveName", async () => {
  if (savingName.value) return;
  const name = nameInput.value.trim();
  if (!name) {
    notify.warning("相册名称不能为空");
    return;
  }
  if (name.length > 100) {
    notify.warning("相册名称不能超过 100 个字符");
    return;
  }
  savingName.value = true;
  try {
    await store.renameAlbum(props.album.id, name, true);
    editingName.value = false;
    notify.success("名称保存成功");
  } catch (e) {
    notify.error("保存名称失败", String(e));
  } finally {
    savingName.value = false;
  }
});

// ---- 说明编辑 ----
const editingDesc = ref(false);
const descInput = ref("");
const savingDesc = ref(false);

function startEditDesc() {
  descInput.value = props.album.description ?? "";
  editingDesc.value = true;
}

const saveDesc = trace("saveDesc", async () => {
  if (savingDesc.value) return;
  savingDesc.value = true;
  try {
    await store.updateAlbum({ id: props.album.id, description: descInput.value.trim() });
    editingDesc.value = false;
    notify.success("说明保存成功");
  } catch (e) {
    notify.error("保存说明失败", String(e));
  } finally {
    savingDesc.value = false;
  }
});

// ---- 地点编辑 ----
const editingLocation = ref(false);
const locationInput = ref("");
const savingLocation = ref(false);
const detectingLocation = ref(false);

const autoDetectLocation = trace("autoDetectLocation", async () => {
  if (detectingLocation.value) return;
  detectingLocation.value = true;
  try {
    const r = await invoke<{ location: string; changed: boolean; lat: number; lon: number }>(
      "auto_detect_album_location",
      { albumId: props.album.id, force: false },
    );
    if (r.changed) {
      const updated = { ...props.album, location: r.location };
      emit("update:album", updated);
    }
    notify.success("自动识别地点成功", `${r.location}（${r.lat.toFixed(4)}, ${r.lon.toFixed(4)}）`);
  } catch (e) {
    const msg = String(e);
    // 「相册内照片无 GPS 坐标」是预期结果而非故障：降级为警告，避免逐相册识别时
    // 红色「失败」toast 一条条摞住不消失（BUG-2026-1121-004）
    if (msg.includes("无 GPS")) {
      notify.warning("未能识别地点", "相册内照片没有 GPS 坐标，可手动填写地点标签");
    } else {
      notify.error("自动识别地点失败", msg);
    }
  } finally {
    detectingLocation.value = false;
  }
});

function startEditLocation() {
  locationInput.value = props.album.location ?? "";
  editingLocation.value = true;
}

const saveLocation = trace("saveLocation", async () => {
  if (savingLocation.value) return;
  savingLocation.value = true;
  try {
    await store.updateAlbum({ id: props.album.id, location: locationInput.value.trim() });
    const updated = { ...props.album, location: locationInput.value.trim() || null };
    emit("update:album", updated);
    editingLocation.value = false;
    notify.success("地点保存成功");
  } catch (e) {
    notify.error("保存地点失败", String(e));
  } finally {
    savingLocation.value = false;
  }
});

// ---- FEAT-118：相册-人物绑定（规则高于人脸识别） ----
const bindingPerson = ref<AlbumPersonBinding | null>(null);
const editingPerson = ref(false);
const personInput = ref("");
const savingPerson = ref(false);

const loadBinding = trace("loadBinding", async () => {
  try {
    bindingPerson.value = await store.getAlbumPersonBinding(props.album.id);
  } catch {
    bindingPerson.value = null; // 查询失败按未绑定展示，不阻塞页面
  }
});

function startEditPerson() {
  personInput.value = bindingPerson.value?.person_name ?? "";
  editingPerson.value = true;
}

const savePerson = trace("savePerson", async () => {
  if (savingPerson.value) return;
  savingPerson.value = true;
  try {
    const name = personInput.value.trim();
    bindingPerson.value = await invoke<AlbumPersonBinding>("bind_album_person_by_name_cmd", {
      albumId: props.album.id,
      personName: name || null,
    });
    editingPerson.value = false;
    notify.success(
      name ? "人物绑定成功" : "已解除绑定",
      name ? `本相册照片将归入人物「${bindingPerson.value?.person_name ?? name}」` : undefined,
    );
  } catch (e) {
    notify.error("绑定人物失败", String(e));
  } finally {
    savingPerson.value = false;
  }
});

// 首次挂载即拉取绑定状态（album 切换时由 watch 重拉）
onMounted(loadBinding);
watch(() => props.album.id, loadBinding);

// ---- 标签编辑 ----
const editingTags = ref(false);
const tagInput = ref("");
const editTags = ref<string[]>([]);
const savingTags = ref(false);

function startEditTags() {
  editTags.value = [...(props.album.tags ?? [])];
  tagInput.value = "";
  editingTags.value = true;
}

function addTag() {
  const t = tagInput.value.trim();
  if (!t) return;
  if (editTags.value.length >= 5) {
    notify.warning("最多只能添加 5 个标签");
    return;
  }
  if (!editTags.value.includes(t)) editTags.value.push(t);
  tagInput.value = "";
}

function removeEditTag(index: number) {
  editTags.value.splice(index, 1);
}

const saveTags = trace("saveTags", async () => {
  if (savingTags.value) return;
  savingTags.value = true;
  try {
    await invoke("update_album_tags", { albumId: props.album.id, tags: editTags.value });
    const updated = { ...props.album, tags: [...editTags.value] };
    emit("update:album", updated);
    editingTags.value = false;
    notify.success("标签保存成功");
  } catch (e) {
    notify.error("保存标签失败", String(e));
  } finally {
    savingTags.value = false;
  }
});
</script>

<template>
  <section class="am m-surface">
    <!-- 封面：完整显示（contain，不裁切），点击 = 软件内看原图 -->
    <button
      class="am-cover"
      type="button"
      :title="album.cover_path ? '查看封面原图' : '点击选择封面'"
      @click="openCoverPicker"
    >
      <img
        v-if="album.cover_path"
        class="am-cover-img"
        :src="fileUrl(album.cover_path)"
        alt="相册封面"
      />
      <span v-else class="am-cover-empty">📷<i>暂无封面</i></span>
      <span class="am-cover-hint">
        {{ settingCover ? "设置中…" : album.cover_path ? "查看原图" : "选择封面" }}
      </span>
    </button>

    <div class="am-info">
      <!-- 标题行：名称 + 地点 / 人物 / 标签（都是身份，不是统计） -->
      <div v-if="!editingName" class="am-title-row">
        <h1 class="am-title" title="点击编辑名称" @click="startEditName">
          {{ album.name }}<span class="am-pencil" aria-hidden="true">✏️</span>
        </h1>
        <button class="tag tag-btn" type="button" title="点击设置地点" @click="startEditLocation">
          📍 {{ album.location || "设置地点" }}
        </button>
        <button
          class="tag tag-btn"
          type="button"
          title="点击设置绑定人物：本相册全部照片将归入该人物"
          @click="startEditPerson"
        >
          👤 {{ bindingPerson?.person_name || "未绑定人物" }}
        </button>
        <span v-for="t in album.tags" :key="t" class="tag">🏷 {{ t }}</span>
        <button class="pbtn pbtn-sm pbtn-ghost" type="button" @click="startEditTags">
          {{ album.tags.length ? "编辑标签" : "添加标签" }}
        </button>
      </div>

      <!-- 名称编辑 -->
      <div v-else class="am-edit-line">
        <input
          v-model="nameInput"
          class="input-sm am-name-input"
          maxlength="100"
          placeholder="相册名称"
          @keydown.enter="saveName"
          @keydown.esc="editingName = false"
        />
        <button class="pbtn pbtn-sm pbtn-primary" :disabled="savingName" @click="saveName">
          {{ savingName ? "保存中…" : "保存" }}
        </button>
        <button class="pbtn pbtn-sm pbtn-ghost" @click="editingName = false">取消</button>
      </div>

      <!-- 路径：点 = 在资源管理器中打开（图标说明它是文件夹，不是图片） -->
      <button class="am-path" type="button" title="在文件资源管理器中打开" @click="openAlbumPath(album.path)">
        📁 {{ album.path }}
      </button>

      <!-- 说明 -->
      <div v-if="!editingDesc" class="am-desc-wrap" title="点击编辑说明" @click="startEditDesc">
        <p class="am-desc">{{ album.description || "暂无说明 · 点击补充这本相册的内容" }}</p>
      </div>
      <div v-else class="am-desc-edit">
        <textarea
          v-model="descInput"
          class="am-textarea"
          rows="3"
          maxlength="500"
          placeholder="介绍一下这个相册的内容…"
        />
        <div class="am-edit-line">
          <button class="pbtn pbtn-sm pbtn-primary" :disabled="savingDesc" @click="saveDesc">
            {{ savingDesc ? "保存中…" : "保存" }}
          </button>
          <button class="pbtn pbtn-sm pbtn-ghost" @click="editingDesc = false">取消</button>
        </div>
      </div>

      <!-- 操作 -->
      <div class="am-actions">
        <button class="pbtn pbtn-sm pbtn-secondary m-pill" :disabled="settingCover" @click="openCoverPicker">
          {{ settingCover ? "设置中…" : "更换封面" }}
        </button>
        <button class="pbtn pbtn-sm pbtn-ghost m-pill" @click="openAlbumPath(album.path)">
          打开文件夹
        </button>
        <button
          v-if="album.folder_id != null"
          class="am-parent"
          type="button"
          :title="`跳转到父相册 ${album.folder_path}`"
          @click="jumpToParentFolder"
        >
          ↰ 所属相册：{{ album.folder_path || "父相册" }}
        </button>
      </div>

      <!-- 地点 / 人物 / 标签的编辑器（点对应标签后在这里展开，不撑开标题行） -->
      <div v-if="editingLocation || editingPerson || editingTags" class="am-editors">
        <div v-if="editingLocation" class="am-edit-line">
          <span class="am-edit-label">地点</span>
          <input
            v-model="locationInput"
            class="input-sm"
            placeholder="如：北京 / 巴黎"
            maxlength="50"
            @keydown.enter="saveLocation"
          />
          <button class="pbtn pbtn-sm pbtn-primary" :disabled="savingLocation" @click="saveLocation">
            保存
          </button>
          <button class="pbtn pbtn-sm pbtn-ghost" :disabled="detectingLocation" @click="autoDetectLocation">
            {{ detectingLocation ? "识别中…" : "自动识别" }}
          </button>
          <button class="pbtn pbtn-sm pbtn-ghost" @click="editingLocation = false">取消</button>
        </div>

        <div v-if="editingPerson" class="am-edit-line">
          <span class="am-edit-label">绑定人物</span>
          <input
            v-model="personInput"
            class="input-sm"
            placeholder="人物名称（留空解除绑定）"
            maxlength="50"
            @keyup.enter="savePerson"
          />
          <button class="pbtn pbtn-sm pbtn-primary" :disabled="savingPerson" @click="savePerson">
            保存
          </button>
          <button class="pbtn pbtn-sm pbtn-ghost" @click="editingPerson = false">取消</button>
        </div>

        <div v-if="editingTags" class="am-tag-editor">
          <div class="am-edit-line">
            <span class="am-edit-label">相册标签</span>
            <input
              v-model="tagInput"
              class="input-sm"
              placeholder="输入标签后回车 / 点添加（最多 5 个）"
              maxlength="20"
              @keyup.enter="addTag"
            />
            <button class="pbtn pbtn-sm pbtn-ghost" @click="addTag">添加</button>
            <button class="pbtn pbtn-sm pbtn-primary" :disabled="savingTags" @click="saveTags">
              保存
            </button>
            <button class="pbtn pbtn-sm pbtn-ghost" @click="editingTags = false">取消</button>
          </div>
          <div class="am-tag-list">
            <span v-for="(t, i) in editTags" :key="i" class="tag tag-chip">
              {{ t }}<button class="tag-del" :title="`移除标签 ${t}`" @click="removeEditTag(i)">×</button>
            </span>
            <span v-if="!editTags.length" class="am-tag-empty">暂无标签</span>
          </div>
        </div>
      </div>
    </div>

    <!-- 规格铭牌：只读参数，不与左侧读数带重复同一个数 -->
    <dl class="spec-plate am-spec">
      <span class="spec-title">SPEC</span>
      <div v-for="r in specRows" :key="r.k" class="spec-row">
        <dt>{{ r.k }}</dt>
        <dd :class="r.cls">{{ r.v }}</dd>
      </div>
    </dl>
  </section>

  <!-- FEAT-244：挑封面 = 在这本相册的照片网格里挑（复用与人像预览同一套网格语言） -->
  <AlbumCoverPicker
    v-if="coverPickerOpen"
    :album-id="album.id"
    :current-cover="album.cover_path"
    @close="coverPickerOpen = false"
    @pick="applyCover"
  />
</template>

<style scoped>
/* 身份横带：封面 / 信息 / 铭牌三列。横带而非左栏 —— 256px 左栏会把照片网格
   从 6 列压到 4 列（FEAT-242 的结论，理由未变）。 */
.am {
  display: grid;
  grid-template-columns: 176px minmax(0, 1fr) auto;
  gap: 16px;
  align-items: start;
  padding: 14px 18px;
  border-radius: var(--r-lg);
  color: var(--ink);
}

/* ---- 封面：完整显示，不裁切 ---- */
.am-cover {
  position: relative;
  width: 176px;
  align-self: stretch;
  min-height: 96px;
  padding: 0;
  border: 0;
  border-radius: var(--r-sm);
  overflow: hidden;
  background: var(--groove-bg);
  box-shadow: var(--e2), inset 0 0 0 1px var(--glass-line);
  cursor: pointer;
  transition: box-shadow var(--dur-2) var(--ease-out);
}
.am-cover:hover {
  box-shadow: var(--e3), inset 0 0 0 1px var(--glass-line-soft);
}
.am-cover:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 2px;
}
/* contain：竖构图 / 超宽构图都留边显示完整，绝不裁掉两头。
   留边露出 --groove-bg 的槽底，读成「照片放在托盘上」，不是「图片缺失」。 */
.am-cover-img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}
.am-cover-empty {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  font-size: 20px;
  color: var(--ink-faint);
}
.am-cover-empty i {
  font-size: 9.5px;
  font-style: normal;
}
.am-cover-hint {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 5px 0 6px;
  font-size: 9.5px;
  color: var(--plate-ink);
  background: linear-gradient(transparent, var(--plate-bg) 45%);
  opacity: 0;
  transition: opacity var(--dur-2) var(--ease-out);
}
.am-cover:hover .am-cover-hint,
.am-cover:focus-visible .am-cover-hint {
  opacity: 1;
}

/* ---- 信息列 ---- */
.am-info {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.am-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.am-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: 22px;
  font-weight: 740;
  line-height: 1.16;
  letter-spacing: -0.028em;
  color: var(--ink);
  cursor: pointer;
}
.am-pencil {
  font-size: 11px;
  opacity: 0;
  transition: opacity var(--dur-2) var(--ease-out);
}
.am-title:hover .am-pencil {
  opacity: 0.7;
}

.tag-btn {
  border: 0;
  font: inherit;
  cursor: pointer;
  transition: background var(--dur-2) var(--ease-out), color var(--dur-2) var(--ease-out);
}
.tag-btn:hover {
  color: var(--ink);
  background: var(--hover-bg);
}
.tag-btn:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 2px;
}

/* 路径：等宽字 + 虚线下划线，读成「地址」而不是可点按钮 */
.am-path {
  align-self: flex-start;
  max-width: 100%;
  padding: 0;
  border: 0;
  background: none;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--ink-soft);
  text-decoration: underline dotted;
  text-underline-offset: 3px;
  cursor: pointer;
}
.am-path:hover {
  color: var(--ink-muted);
}

.am-desc-wrap {
  cursor: pointer;
}
.am-desc {
  margin: 0;
  max-width: 680px;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--ink-muted);
}
.am-desc-wrap:hover .am-desc {
  color: var(--ink);
}

.am-desc-edit {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-width: 680px;
}
.am-textarea {
  width: 100%;
  padding: 8px 10px;
  border: 1px solid var(--line-strong);
  border-radius: var(--r-xs);
  background: var(--input-bg);
  box-shadow: var(--edge);
  color: var(--ink);
  font: inherit;
  font-size: 12.5px;
  line-height: 1.55;
  resize: vertical;
  outline: none;
}
.am-textarea:focus {
  outline: 2px solid var(--focus);
  outline-offset: 1px;
  border-color: transparent;
}

.am-actions {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  margin-top: 2px;
}
.am-parent {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 10px;
  border: 1px solid var(--line-strong);
  border-radius: 999px;
  background: none;
  font: inherit;
  font-size: 11.5px;
  color: var(--ink-muted);
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), border-color var(--dur-2) var(--ease-out);
}
.am-parent:hover {
  color: var(--ink);
  border-color: var(--brand-line);
}

/* ---- 编辑器（放在信息列内，不撑开标题行） ---- */
.am-editors {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin-top: 4px;
  padding-top: 9px;
  border-top: 1px solid var(--line);
}
.am-edit-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.am-edit-label {
  font-size: 11px;
  font-weight: 620;
  color: var(--ink-soft);
  min-width: 56px;
}
.am-name-input {
  min-width: 260px;
}
.input-sm {
  height: 28px;
  padding: 0 9px;
  border: 1px solid var(--line-strong);
  border-radius: var(--r-xs);
  background: var(--input-bg);
  box-shadow: var(--edge);
  color: var(--ink);
  font: inherit;
  font-size: 12px;
  outline: none;
}
.input-sm:focus {
  outline: 2px solid var(--focus);
  outline-offset: 1px;
  border-color: transparent;
}
.am-tag-list {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
  padding-left: 62px;
}
.tag-chip {
  gap: 4px;
}
.tag-del {
  padding: 0;
  border: 0;
  background: none;
  color: inherit;
  font: inherit;
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
  opacity: 0.6;
}
.tag-del:hover {
  opacity: 1;
  color: var(--red-text);
}
.am-tag-empty {
  font-size: 11.5px;
  color: var(--ink-faint);
}

/* ---- 规格铭牌 ---- */
.am-spec {
  align-self: start;
  min-width: 208px;
  margin: 0;
}
.am-spec .spec-title {
  display: block;
  margin-bottom: 5px;
}

/* ---- 窄屏：铭牌让位，封面缩到 120px ---- */
@media (max-width: 1100px) {
  .am {
    grid-template-columns: 120px minmax(0, 1fr);
  }
  .am-cover {
    width: 120px;
  }
  .am-spec {
    display: none;
  }
  .am-title {
    font-size: 19px;
  }
}
</style>
