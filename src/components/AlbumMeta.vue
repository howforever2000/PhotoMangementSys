<script setup lang="ts">
import { computed, ref, watch, onMounted, nextTick } from "vue";
import { useRouter } from "vue-router";
import { invoke, convertFileSrc } from "@tauri-apps/api/core";
import { useAlbumStore } from "../stores/album";
import type { Album } from "../types/album";
import type { AlbumPersonBinding } from "../types/album";
import type { PhotoLocationBatchOutcome } from "../types/content";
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

/* ---- 只读事实（首拍 / 创建 / 更新 / 状态）：放在标题下，一条横排 ----
 *
 * 为什么不再单独占右列：五条「小标签 + 小数值」竖成一列时，每一行都只有
 * 两三个字，读者要竖着扫五遍才能拼出「这本相册是什么时候的」。
 * 横排成一行之后它读起来是一句话，而且**不再和标题抢宽度** ——
 * 原来那列是 auto 宽、内容定宽，标题区被压得很窄，长相册名只能折行。
 *
 * 为什么去掉了「目录」：紧下面那行 `.am-path` 已经把完整路径写出来了，
 * 而「目录」正是那条路径的最后一段 —— 同一个字符串在同一屏出现两次。
 * 「状态（已入库）」保留：它是判读结论，不是路径的一部分。 */
function fmtDate(ts: number | null | undefined): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleDateString();
}
const factItems = computed(() => {
  const a = props.album;
  const scanned = a.scanned_photo_count > 0;
  return [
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
  // FEAT-280：编辑态用「省\市」模板（四川省\成都市），存库/展示统一为「省 · 市」中间点形式
  locationInput.value = (props.album.location ?? "").replace(/\s*·\s*/g, "\\");
  editingLocation.value = true;
}

/** FEAT-280：相册绑定地点 → 把相册内无地点的照片绑定该地点（只对无地点生效） */
const syncingLocation = ref(false);
const syncLocationToPhotos = trace("syncLocationToPhotos", async () => {
  if (syncingLocation.value) return;
  syncingLocation.value = true;
  try {
    const out = await invoke<PhotoLocationBatchOutcome>("sync_album_location_to_photos", {
      albumId: props.album.id,
    });
    const loc = out.location ?? props.album.location ?? "";
    if (out.updated > 0) {
      emit("update:album", { ...props.album, location: loc });
      notify.success(
        "已绑定相册地点",
        `已为 ${out.updated} 张无地点的照片绑定「${loc}」` +
          (out.skipped ? `（${out.skipped} 张已有地点，已跳过）` : ""),
      );
    } else {
      notify.info(
        "没有需要绑定的照片",
        out.skipped ? `相册内 ${out.skipped} 张已入库照片均已有地点` : "相册内暂无已入库照片",
      );
    }
  } catch (e) {
    notify.error("绑定相册地点失败", String(e));
  } finally {
    syncingLocation.value = false;
  }
});

const saveLocation = trace("saveLocation", async () => {
  if (savingLocation.value) return;
  savingLocation.value = true;
  try {
    await store.updateAlbum({ id: props.album.id, location: locationInput.value.trim() });
    // FEAT-280：保存后自动把相册内无地点的照片绑定为该地点（失败不影响相册地点本身）
    let normalized = locationInput.value.trim() || null;
    let synced = 0;
    let skipped = 0;
    try {
      const out = await invoke<PhotoLocationBatchOutcome>("sync_album_location_to_photos", {
        albumId: props.album.id,
      });
      normalized = out.location ?? normalized;
      synced = out.updated;
      skipped = out.skipped;
    } catch {
      /* 相册地点清空（未绑定）时会报错，忽略即可 */
    }
    const updated = { ...props.album, location: normalized };
    emit("update:album", updated);
    editingLocation.value = false;
    if (synced > 0) {
      notify.success(
        "地点保存成功",
        `已为相册内 ${synced} 张无地点的照片绑定「${normalized}」` +
          (skipped ? `（${skipped} 张已有地点，已跳过）` : ""),
      );
    } else {
      notify.success("地点保存成功");
    }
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
  // 打开即聚焦：用户已经表达了「我要加标签」，不该再点一次输入框。
  // nextTick 等 v-else 分支渲染出 input 之后才拿得到元素。
  void nextTick(() => tagInputEl.value?.focus());
}
/** 标签输入框（就地展开时聚焦用） */
const tagInputEl = ref<HTMLInputElement | null>(null);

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
  <section class="am">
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
      <!-- 标题行：名称 + 地点 / 人物（都是身份，不是统计）。
           标签**不在这里** —— 它有自己的行（见下方 .am-tags-row）：
           标签数量不定，混在标题行会把标题挤到换行，且「添加标签」按钮
           会和标题一起滚动位置，点开编辑器后输入框离按钮很远。 -->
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

      <!-- 只读事实：标题底下一行说完「哪年拍的 / 什么时候创建 / 入库没有」。
           与下面的说明、操作同属一列，不再单独占右侧一栏。 -->
      <dl class="am-facts">
        <div v-for="r in factItems" :key="r.k" class="fact">
          <dt>{{ r.k }}</dt>
          <dd :class="r.cls">{{ r.v }}</dd>
        </div>
      </dl>

      <!-- 标签行：标签 + 编辑入口同一行；点开后就地换成输入框，
           不再跳到页面底部的编辑器区（用户看不到输入框 = 「加不了标签」）。
           v-if / v-else 而不是两个块：同一时刻只应有一份控件，
           否则会出现「两个添加按钮」。 -->
      <div v-if="!editingTags" class="am-tags-row">
        <span class="am-tags-label">相册标签</span>
        <span v-for="t in album.tags" :key="t" class="tag">🏷 {{ t }}</span>
        <span v-if="!album.tags.length" class="am-tag-empty">暂无标签</span>
        <button class="pbtn pbtn-sm pbtn-ghost" type="button" @click="startEditTags">
          {{ album.tags.length ? "编辑标签" : "添加标签" }}
        </button>
      </div>
      <div v-else class="am-tags-row is-editing">
        <span class="am-tags-label">相册标签</span>
        <input
          ref="tagInputEl"
          v-model="tagInput"
          class="input-sm am-tag-input"
          placeholder="输入标签后回车（最多 5 个）"
          maxlength="20"
          @keydown.enter.prevent="addTag"
          @keydown.esc="editingTags = false"
        />
        <button class="pbtn pbtn-sm pbtn-secondary" :disabled="editTags.length >= 5" @click="addTag">
          添加
        </button>
        <button class="pbtn pbtn-sm pbtn-primary" :disabled="savingTags" @click="saveTags">
          {{ savingTags ? "保存中…" : "保存" }}
        </button>
        <button class="pbtn pbtn-sm pbtn-ghost" @click="editingTags = false">取消</button>
        <span v-if="editTags.length" class="am-tag-chips">
          <span v-for="(t, i) in editTags" :key="i" class="tag tag-chip">
            {{ t }}<button class="tag-del" :title="`移除标签 ${t}`" @click="removeEditTag(i)">×</button>
          </span>
        </span>
      </div>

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

      <!-- 地点 / 人物的编辑器（点对应标签后就地展开）。
           标签不在这里 —— 它有自己的一行（.am-tags-row），点开即就地换输入框。 -->
      <div v-if="editingLocation || editingPerson" class="am-editors">
        <div v-if="editingLocation" class="am-edit-line">
          <span class="am-edit-label">地点</span>
          <input
            v-model="locationInput"
            class="input-sm"
            placeholder="模板：四川省\成都市（留空清除）"
            maxlength="50"
            @keydown.enter="saveLocation"
          />
          <button class="pbtn pbtn-sm pbtn-primary" :disabled="savingLocation" @click="saveLocation">
            保存
          </button>
          <button class="pbtn pbtn-sm pbtn-ghost" :disabled="detectingLocation" @click="autoDetectLocation">
            {{ detectingLocation ? "识别中…" : "自动识别" }}
          </button>
          <button
            class="pbtn pbtn-sm pbtn-ghost"
            :disabled="syncingLocation || !album.location"
            :title="album.location ? `把相册内无地点的照片绑定为「${album.location}」` : '请先保存相册地点'"
            @click="syncLocationToPhotos"
          >
            {{ syncingLocation ? "同步中…" : "同步到无地点照片" }}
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
      </div>
    </div>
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
/* 身份区：封面 + 信息两列，**平铺、无卡片**。
   横带而非左栏 —— 256px 左栏会把照片网格从 6 列压到 4 列
   （FEAT-242 的结论，理由未变）。

   这一版去掉的东西：外层不再是 `.m-surface`（没有边框 / 渐变底 / 阴影），
   右侧也不再是独立的深色铭牌板。理由是整页已经是「读数带平铺 + 工作窗」，
   身份区单独套一块玻璃，读起来像「页面上先放了一个盒子，盒子里才是相册」；
   而 SPEC 那种深色板与旁边的读数带是两套信息语言，同屏并列会互相削弱。 */
.am {
  display: grid;
  /* 两列：封面 + 信息。原来还有第三列放 SPEC 铭牌，
     现在那几条并进信息列了 —— 第三列 auto 宽会把标题区挤窄。 */
  grid-template-columns: 176px minmax(0, 1fr);
  gap: 20px;
  align-items: start;
  padding: 4px 0 6px;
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
  /* 封面内的空态说明：这是**图内**的一层小字，与页面的正文层级无关，
     所以不跟随 --ad-fs（跟着正文变大会把「暂无封面」撑出封面框）。 */
  font-size: 10px;
  font-style: normal;
}
.am-cover-hint {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 5px 0 6px;
  /* 与 .am-cover-empty 同一档：都是封面图内的说明层，不属于页面正文 */
  font-size: 10px;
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
  font-size: var(--ad-fs);
  opacity: 0;
  transition: opacity var(--dur-2) var(--ease-out);
}
.am-title:hover .am-pencil {
  opacity: 0.7;
}

/* 本页所有标签（地点 / 人物 / 相册标签 / 编辑器里的 chips）统一到正文档。
   来源是三处不同规则：pearl-glass 的 `.pg .tag` 是 12px、全局 `.tag` 13px、
   本组件内还有 12px —— 同一行里出现三种字号，看起来像三种不同重要性的东西，
   实际都是同一层「相册身份」。这里在本组件作用域内一次性压平。 */
.am :deep(.tag),
.am .tag {
  font-size: var(--ad-fs);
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

/* 路径：等宽字 + 虚线下划线，读成「地址」而不是可点按钮。
   字号与其他正文一致（--ad-fs）：等宽字在**同一字号下**看起来已经小一号，
   再压到 11px 就会变成「这行是注释」的观感。 */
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
  font-size: var(--ad-fs);
  line-height: 1.5;
  color: var(--ink-muted);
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
/* 说明与其他正文同字号；只有缩进宽度不同（文案长度不一，行宽要收） */
.am-desc {
  margin: 0;
  max-width: 680px;
  font-size: var(--ad-fs);
  line-height: 1.5;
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
  font-size: var(--ad-fs);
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
  font-size: var(--ad-fs);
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
  font-size: var(--ad-fs);
  font-weight: 620;
  color: var(--ink-muted);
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
  font-size: var(--ad-fs);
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
  font-size: var(--ad-fs);
  line-height: 1;
  cursor: pointer;
  opacity: 0.6;
}
.tag-del:hover {
  opacity: 1;
  color: var(--red-text);
}
.am-tag-empty {
  font-size: var(--ad-fs);
  color: var(--ink-muted);
}

/* ---- 标签行：与事实行、说明同一字号；标签与编辑入口同一行 ---- */
.am-tags-row {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  font-size: var(--ad-fs);
  line-height: 1.5;
}
/* 行首「相册标签」与事实行的标签同款：同字号、弱一档色 */
.am-tags-label {
  flex: none;
  color: var(--ink-muted);
}
.am-tag-input {
  min-width: 200px;
}
.am-tag-chips {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}

/* ---- 只读事实：标题下一行的横排读数 ----
   四条「标签 值」用间隔点连起来，读成一句话而不是一张表。
   与上方路径、下方说明同一列、**同一字号**（--ad-fs）：
   之前是「9.5px 大写标签 + 11px 值」，同一行里两套字号，
   读起来前半截像注释、后半截像正文。现在只用字色轻重（--ink-muted）
   与等宽字来区分，字号保持一致。 */
.am-facts {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 0;
  margin: 0;
  font-size: var(--ad-fs);
  line-height: 1.5;
}
.fact {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  min-width: 0;
}
/* 每项之间一个间隔点；首项不加 */
.fact + .fact::before {
  content: "·";
  margin: 0 9px;
  color: var(--ink-muted);
  font-size: var(--ad-fs);
}
.fact dt {
  flex: none;
  font-size: var(--ad-fs);
  /* 标签与值同字号时靠字色分主次：标签弱一档，值用主色。
     两者都不压小字号 —— 压字号是上一版「小字一堆」的成因。 */
  color: var(--ink-muted);
}
.fact dd {
  margin: 0;
  font-family: var(--font-mono);
  font-size: var(--ad-fs);
  color: var(--ink);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* ---- 窄屏：封面缩到 120px ---- */
@media (max-width: 1100px) {
  .am {
    grid-template-columns: 120px minmax(0, 1fr);
    gap: 14px;
  }
  .am-cover {
    width: 120px;
  }
  .am-title {
    font-size: 19px;
  }
}
</style>
