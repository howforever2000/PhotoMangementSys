<script setup lang="ts">
/**
 * 主题 / 皮肤设置弹窗（2026-12 界面精修重写）
 *
 * 结构：左「实时预览」+ 右「设置」，两栏。
 *  - 预览把当前外观真实画一遍（背景层 + 卡片 + 侧栏项 + 主/次按钮 + 读数），
 *    材质走 v-glass，所以换材质/换预设/拖透明度都能立刻看到结果 ——
 *    以前只能靠关掉弹窗去页面上看，改一次要来回切。
 *  - 设置区保留原来的两页签：预定义效果（内置预设 + 我的预设）/ 自定义效果
 *    （材质 + 组件色调 + 背景）。**自定义预设与材质选择的能力一项没减**：
 *    存为预设、套用、删除、上限 6 个、三档材质，全部照旧。
 *
 * 与旧版的差别（都是"看得见但不改能力"的）：
 *  1) 材质从三段按钮改成三张带样例的卡片（注册表驱动，加材质仍然只改 materials.ts）；
 *  2) 预定义页的说明文字去掉了误留的 Markdown 星号，并压缩成一行；
 *  3) 预览下方给出「模式 / 材质 / 透明度 / 文字对比」四个读数，
 *     把原来散在自定义页里的可读性提示提到显眼处。
 *
 * 样式：沿用全局 .pm-*（pm-dialog.css）+ 本组件 scoped 的 .td-*。
 * 由 App.vue 全局渲染（任何页面都能通过命令面板 / 顶栏按钮打开）。
 */
import { onBeforeUnmount, onMounted, ref, computed, nextTick } from "vue";
import { DEFAULT_WALLPAPER, useThemeStore } from "../stores/theme";
import { normalizeHex } from "../utils/color";
/* FEAT-252：材质选项与文案由注册表生成 —— 加材质只改 theme/materials.ts */
import { MATERIALS, getMaterial, type MaterialId } from "../theme/materials.ts";
import { ALL_PRESETS, PRESET_GROUPS, matchesPreset, presetGradient } from "../utils/presets";
import {
  MAX_CUSTOM_PRESETS,
  addCustomPreset,
  customPresetFromPrefs,
  normalizeName,
  readCustomPresets,
  removeCustomPreset,
  type CustomPreset,
} from "../utils/customPresets";
import PmColorPicker from "./ui/PmColorPicker.vue";

const emit = defineEmits<{ close: [] }>();
const theme = useThemeStore();

/* ---------------- 页签（role=tablist + 方向键） ---------------- */
const TABS = [
  { id: "preset", label: "预定义效果" },
  { id: "custom", label: "自定义效果" },
] as const;
type TabId = (typeof TABS)[number]["id"];
const activeTab = ref<TabId>("preset");

/** 当前材质的定义（由注册表给，加材质不用改这里） */
const activeMaterial = computed(() => getMaterial(theme.material));

function onTabKey(e: KeyboardEvent) {
  if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
  e.preventDefault();
  activeTab.value = activeTab.value === "preset" ? "custom" : "preset";
}

/* ---------------- 预定义效果（两组：深色 / 浅色） ---------------- */
function applyPreset(p: (typeof ALL_PRESETS)[number]) {
  theme.applyPreset(p);
}

/** 当前偏好命中的预设 id（跨两组查，决定选中态高亮） */
const activePresetId = computed(() => {
  const all = PRESET_GROUPS.flatMap((g) => g.items);
  const hit = all.find((p) =>
    matchesPreset(p, {
      bgStyle: theme.bgStyle,
      gradFrom: theme.gradFrom,
      gradMid: theme.gradMid,
      gradTo: theme.gradTo,
      compColor: theme.compColor,
      compAlpha: theme.compAlpha,
    }),
  );
  return hit?.id ?? "";
});

/** 命中的预设名（预览下方的读数用；未命中任何预设时为空） */
const activePresetName = computed(() => {
  const all = PRESET_GROUPS.flatMap((g) => g.items);
  return all.find((p) => p.id === activePresetId.value)?.name ?? "";
});

/* ---------------- 我的预设（FEAT-118，最多 6 个） ---------------- */
const customPresets = ref<CustomPreset[]>(readCustomPresets());
const namingOpen = ref(false);
const nameDraft = ref("");
const nameInput = ref<HTMLInputElement | null>(null);
/** 满了就不再给"存为预设"的入口，而是直接说明要先删一个 */
const customFull = computed(() => customPresets.value.length >= MAX_CUSTOM_PRESETS);

function persistCustom(next: CustomPreset[]) {
  customPresets.value = next;
  try {
    localStorage.setItem("pm-theme.customPresets", JSON.stringify(next));
  } catch {
    /* 配额满/被禁用：本次会话可用，只是不持久化 */
  }
}

function openNaming() {
  if (customFull.value) return;
  namingOpen.value = true;
  nameDraft.value = "";
  void nextTick(() => nameInput.value?.focus());
}

function saveCustom() {
  if (customFull.value) return;
  const preset = customPresetFromPrefs(theme.$state as never, normalizeName(nameDraft.value));
  const res = addCustomPreset(customPresets.value, preset);
  if (!res.ok) return;
  persistCustom(res.list);
  namingOpen.value = false;
  activeTab.value = "preset";
}

function dropCustom(id: string) {
  persistCustom(removeCustomPreset(customPresets.value, id));
}

/** 自定义预设的预览渐变（与 presetGradient 同一条表达式，只是入参少个 material） */
function customGradient(p: CustomPreset) {
  return `linear-gradient(${p.angle}deg, ${p.colors[0]}, ${p.colors[1]}, ${p.colors[2]})`;
}

function applyCustom(p: CustomPreset) {
  theme.applyPreset({
    id: p.id,
    name: p.name,
    mode: p.mode,
    colors: p.colors,
    angle: p.angle,
    compColor: p.compColor,
    compAlpha: p.compAlpha,
    material: "plain",
  });
}

const activeCustomId = computed(() => {
  const hit = customPresets.value.find((p) =>
    matchesPreset(
      { ...p, material: "plain" } as never,
      {
        bgStyle: theme.bgStyle,
        gradFrom: theme.gradFrom,
        gradMid: theme.gradMid,
        gradTo: theme.gradTo,
        compColor: theme.compColor,
        compAlpha: theme.compAlpha,
      },
    ),
  );
  return hit?.id ?? "";
});

/** 角度滑块可用性：背景必须处于渐变态（纯色/背景图下改角度无可见效果 → 禁用） */
const angleEnabled = computed(() => theme.bgStyle === "gradient");

/* ---------------- 材质 ---------------- */
function setMaterial(id: MaterialId) {
  theme.material = id;
  theme.persist();
}

/* ---------------- 取色器（自绘，替代系统弹窗的无限历史色） ---------------- */
type ColorField = "compColor" | "bgColor" | "gradFrom" | "gradMid" | "gradTo";
const colorTarget = ref<{ field: ColorField; title: string } | null>(null);
const colorValue = computed(() => (colorTarget.value ? theme[colorTarget.value.field] : "#ffffff"));

function openColor(field: ColorField, title: string) {
  colorTarget.value = { field, title };
}

function commitColor(v: string) {
  if (!colorTarget.value) return;
  theme[colorTarget.value.field] = v;
  theme.persist();
}

/* ---------------- 自定义效果 ---------------- */
const bgFileInput = ref<HTMLInputElement | null>(null);

/** 组件色调色号输入：支持 #ffffff / ffffff / #fff；非法输入回滚为当前值 */
function setCompHex(e: Event) {
  const el = e.target as HTMLInputElement;
  const next = normalizeHex(el.value, theme.compColor);
  theme.compColor = next;
  el.value = next;
  theme.persist();
}

function setBgStyle(v: string) {
  theme.bgStyle = v as "image" | "gradient" | "color";
  theme.persist();
}

/** 压缩选中的图片：最长边限制 1920px、JPEG 0.85，避免 data URL 撑爆 localStorage */
function compressImage(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const max = 1920;
      const scale = Math.min(1, max / Math.max(img.width, img.height));
      const w = Math.max(1, Math.round(img.width * scale));
      const h = Math.max(1, Math.round(img.height * scale));
      const canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      canvas.getContext("2d")!.drawImage(img, 0, 0, w, h);
      URL.revokeObjectURL(url);
      resolve(canvas.toDataURL("image/jpeg", 0.85));
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error("图片读取失败"));
    };
    img.src = url;
  });
}

async function onBgFile(e: Event) {
  const input = e.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  try {
    const data = await compressImage(file);
    theme.saveImage(data);
    theme.bgStyle = "image";
    theme.persist();
  } catch (err) {
    console.error("背景图设置失败:", err);
  }
  input.value = "";
}

function clearBgImage() {
  theme.saveImage("");
  if (theme.bgStyle === "image") {
    theme.bgStyle = "color";
    theme.persist();
  }
}

function chooseBgImage() {
  bgFileInput.value?.click();
}

/* ---------------- Esc 关闭（组件自持） ---------------- */
function onKey(e: KeyboardEvent) {
  if (e.key !== "Escape") return;
  // 取色器叠在本弹窗之上：Esc 先关它（PmColorPicker 自己处理），
  // 这里必须让行，否则一次 Esc 会把两层一起关掉。
  if (colorTarget.value) return;
  e.preventDefault();
  e.stopPropagation();
  emit("close");
}
onMounted(() => document.addEventListener("keydown", onKey, true));
onBeforeUnmount(() => document.removeEventListener("keydown", onKey, true));
</script>

<template>
  <teleport to="body">
    <div class="pm-modal" @click.self="emit('close')">
      <div
        class="pm-dialog pm-dialog-wide td-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="td-title"
        :style="theme.dialogVarStyle"
      >
        <div class="pm-dialog-head td-head">
          <div class="td-head-copy">
            <h3 id="td-title">主题 / 皮肤</h3>
            <span class="pm-hint">主页与各页共用 · 设置自动保存</span>
          </div>
          <button class="td-close" type="button" aria-label="关闭主题设置" @click="emit('close')">
            ×
          </button>
        </div>

        <div class="td-body">
          <!-- ═══════════ 左：实时预览 ═══════════ -->
          <aside class="td-preview" aria-label="外观实时预览">
            <div class="td-stage">
              <div class="td-stage-bg" :style="theme.layerBase"></div>
              <div v-if="theme.layerImage" class="td-stage-img" :style="theme.layerImage"></div>
              <div v-if="theme.layerScrim" class="td-stage-scrim" :style="theme.layerScrim"></div>

              <div class="td-stage-content">
                <div class="td-stage-top">
                  <span class="td-brand">栖影</span>
                  <span class="td-crumb">相册库 · 预览</span>
                </div>

                <div v-glass class="td-card" :style="theme.cardStyle">
                  <div class="td-card-head">
                    <strong>相册库</strong>
                    <span class="td-chip">8 个相册</span>
                  </div>
                  <p class="td-card-text">340 张照片 · 已入库 163 · 待入库 0</p>
                  <div class="td-card-actions">
                    <span class="td-btn td-btn-primary">主要操作</span>
                    <span class="td-btn">次要操作</span>
                  </div>
                </div>

                <div v-glass class="td-rail" :style="theme.cardStyle">
                  <span class="td-rail-item is-active">当前分区</span>
                  <span class="td-rail-item">其他分区</span>
                  <span class="td-rail-item">更多分区</span>
                </div>
              </div>
            </div>

            <dl class="td-readout">
              <div>
                <dt>模式</dt>
                <dd>{{ theme.isDark ? "深色" : "浅色" }}</dd>
              </div>
              <div>
                <dt>材质</dt>
                <dd>{{ activeMaterial.label }}</dd>
              </div>
              <div>
                <dt>组件透明度</dt>
                <dd>{{ Math.round(theme.compAlpha * 100) }}%</dd>
              </div>
              <div>
                <dt>文字对比</dt>
                <dd :class="{ 'is-warn': theme.readability.worst < 4.5 }">
                  {{ theme.readability.worst.toFixed(1) }}:1
                </dd>
              </div>
            </dl>
            <p class="td-readout-note">
              {{ activePresetName ? `当前预设：${activePresetName}` : "当前为自定义配色" }}
              · 材质与配色互不覆盖
            </p>
          </aside>

          <!-- ═══════════ 右：设置 ═══════════ -->
          <div class="td-panel">
            <div class="pm-tabs" role="tablist" aria-label="主题设置页签" @keydown="onTabKey">
              <button
                v-for="t in TABS"
                :id="`tab-${t.id}`"
                :key="t.id"
                class="pm-tab"
                type="button"
                role="tab"
                :aria-selected="activeTab === t.id"
                :aria-controls="`panel-${t.id}`"
                :tabindex="activeTab === t.id ? 0 : -1"
                @click="activeTab = t.id"
              >
                {{ t.label }}
              </button>
            </div>

            <!-- ============ 预定义效果 ============ -->
            <div
              v-show="activeTab === 'preset'"
              id="panel-preset"
              class="td-scroll"
              role="tabpanel"
              aria-labelledby="tab-preset"
            >
              <p class="pm-hint td-lead">
                点一下整套应用：渐变三色 + 组件色 + 深浅模式（「松绿混色」等彩色预设还会改变智慧相册
                仪表墙的强调色与光晕）。材质不受影响，仍在「自定义效果」里单独选。
              </p>

              <!-- 默认卡（FEAT-094）：点一下回到「启动封面 + 落日金」，与底部的「恢复默认」等价 -->
              <button
                class="pm-preset pm-preset-default"
                :class="{ on: theme.isStartupCover }"
                type="button"
                :aria-pressed="theme.isStartupCover"
                @click="theme.reset()"
              >
                <span
                  class="pm-preset-swatch pm-preset-cover"
                  :style="{ backgroundImage: `url(${DEFAULT_WALLPAPER})` }"
                ></span>
                <span class="pm-preset-name">
                  <span>启动封面（默认）</span>
                  <span class="pm-preset-badge">壁纸 · {{ Math.round(theme.bgOpacity * 100) }}%</span>
                </span>
                <span class="pm-preset-dots">
                  <i style="background: #2b2140"></i>
                  <i style="background: #e8a33d"></i>
                  <i style="background: #ffd9a0"></i>
                </span>
                <span v-if="theme.isStartupCover" class="pm-preset-check" aria-hidden="true">✓</span>
              </button>

              <div v-for="g in PRESET_GROUPS" :key="g.group" class="pm-preset-group">
                <div class="pm-preset-group-head">
                  <span class="pm-preset-group-title">{{ g.title }}</span>
                  <span class="pm-preset-group-note">{{ g.note }}</span>
                </div>
                <div class="pm-presets">
                  <button
                    v-for="p in g.items"
                    :key="p.id"
                    class="pm-preset"
                    :class="{ on: activePresetId === p.id }"
                    type="button"
                    :aria-pressed="activePresetId === p.id"
                    @click="applyPreset(p)"
                  >
                    <span
                      class="pm-preset-swatch"
                      :style="{ background: presetGradient(p, theme.gradAngle) }"
                    ></span>
                    <span class="pm-preset-name">
                      <span>{{ p.name }}</span>
                      <span class="pm-preset-badge">
                        {{ p.mode === "dark" ? "深色" : "浅色" }} · {{ Math.round(p.compAlpha * 100) }}%
                      </span>
                    </span>
                    <span class="pm-preset-dots">
                      <i v-for="c in p.colors" :key="c" :style="{ background: c }"></i>
                      <i :style="{ background: p.compColor }" title="组件色"></i>
                      <i v-if="p.accent" :style="{ background: p.accent }" title="仪表墙强调色"></i>
                    </span>
                    <span v-if="activePresetId === p.id" class="pm-preset-check" aria-hidden="true">✓</span>
                  </button>
                </div>
              </div>

              <!-- ══ 我的预设（FEAT-118）══ -->
              <div class="pm-preset-group">
                <div class="pm-preset-group-head">
                  <span class="pm-preset-group-title">我的预设</span>
                  <span class="pm-preset-group-note">
                    {{ customPresets.length }} / {{ MAX_CUSTOM_PRESETS }} · 在「自定义效果」里调好后可存为预设
                  </span>
                </div>
                <div v-if="customPresets.length" class="pm-presets">
                  <div
                    v-for="p in customPresets"
                    :key="p.id"
                    class="pm-preset pm-preset-custom"
                    :class="{ on: activeCustomId === p.id }"
                  >
                    <button
                      class="pm-preset-hit"
                      type="button"
                      :aria-pressed="activeCustomId === p.id"
                      :aria-label="`套用我的预设 ${p.name}`"
                      @click="applyCustom(p)"
                    >
                      <span class="pm-preset-swatch" :style="{ background: customGradient(p) }"></span>
                      <span class="pm-preset-name">
                        <span>{{ p.name }}</span>
                        <span class="pm-preset-badge">
                          {{ p.mode === "dark" ? "深色" : "浅色" }} · {{ Math.round(p.compAlpha * 100) }}%
                        </span>
                      </span>
                      <span class="pm-preset-dots">
                        <i v-for="c in p.colors" :key="c" :style="{ background: c }"></i>
                        <i :style="{ background: p.compColor }" title="组件色"></i>
                      </span>
                      <span v-if="activeCustomId === p.id" class="pm-preset-check" aria-hidden="true">✓</span>
                    </button>
                    <button
                      class="pm-preset-del"
                      type="button"
                      :aria-label="`删除我的预设 ${p.name}`"
                      title="删除这个预设"
                      @click.stop="dropCustom(p.id)"
                    >
                      ×
                    </button>
                  </div>
                </div>
                <p v-else class="pm-preset-empty">
                  还没有自定义预设。到「自定义效果」调好颜色、角度与组件色，点「存为预设」就能留在这里
                </p>
              </div>

              <!-- 角度：作用于当前预设渐变；未套用预设（背景非渐变）时禁用 -->
              <label class="pm-range" :class="{ 'pm-range-off': !angleEnabled }">
                <span>角度</span>
                <input
                  type="range"
                  v-model.number="theme.gradAngle"
                  min="0"
                  max="360"
                  :disabled="!angleEnabled"
                  aria-label="预设渐变角度"
                  @change="theme.persist()"
                />
                <b>{{ theme.gradAngle }}°</b>
              </label>
              <p v-if="!angleEnabled" class="pm-hint td-note">先点一套预设应用后即可调角度</p>
            </div>

            <!-- ============ 自定义效果 ============ -->
            <div
              v-show="activeTab === 'custom'"
              id="panel-custom"
              class="td-scroll"
              role="tabpanel"
              aria-labelledby="tab-custom"
            >
              <div class="pm-section">
                <div class="pm-section-title">卡片材质</div>
                <div class="td-mats" role="radiogroup" aria-label="卡片材质">
                  <button
                    v-for="m in MATERIALS"
                    :key="m.id"
                    class="td-mat"
                    :class="[`is-${m.id}`, { on: theme.material === m.id }]"
                    type="button"
                    role="radio"
                    :aria-checked="theme.material === m.id"
                    @click="setMaterial(m.id)"
                  >
                    <span class="td-mat-sample" aria-hidden="true"></span>
                    <span class="td-mat-name">{{ m.label }}</span>
                    <span class="td-mat-hint">{{ m.hint }}</span>
                  </button>
                </div>
                <p class="pm-hint td-note">
                  全局生效：卡片、面板、仪表墙 widget 一并用这一套材质。套用预设不会改它。
                </p>
              </div>

              <div class="pm-section">
                <div class="pm-section-title">组件色调</div>
                <p class="pm-hint pm-comp-hint">卡片 / 面板等组件的底色 · 默认白色</p>
                <div class="pm-color-row">
                  <button
                    class="pm-swatch-btn"
                    type="button"
                    :style="{ background: theme.compColor }"
                    aria-label="组件色调色块（点击打开调色盘）"
                    title="点击选择颜色"
                    @click="openColor('compColor', '组件色调')"
                  ></button>
                  <input
                    class="pm-hex pm-mono"
                    type="text"
                    :value="theme.compColor"
                    maxlength="7"
                    spellcheck="false"
                    aria-label="组件色调色号，如 #ffffff"
                    @change="setCompHex"
                    @keydown.enter="setCompHex"
                  />
                </div>
                <label class="pm-range">
                  <span>组件透明度</span>
                  <input
                    type="range"
                    v-model.number="theme.compAlpha"
                    min="0"
                    max="0.9"
                    step="0.01"
                    aria-label="组件玻璃透明度（不透明度）"
                    @change="theme.persist()"
                  />
                  <b>{{ Math.round(theme.compAlpha * 100) }}%</b>
                </label>
                <p class="pm-hint td-note" :class="{ 'pm-warn': theme.readability.worst < 4.5 }">
                  实测最深色带上的文字对比 ≈ {{ theme.readability.worst.toFixed(1) }}:1
                  <template v-if="theme.readability.worst < 4.5">
                    （低于 4.5:1：背景明暗差较大，透明度低时暗带上的字会看不清——调高透明度，或换一套深色预设）
                  </template>
                </p>

                <!-- FEAT-087：全局饱和度 -->
                <label class="pm-range">
                  <span>全局饱和度</span>
                  <input
                    type="range"
                    v-model.number="theme.saturation"
                    min="0.4"
                    max="1.5"
                    step="0.05"
                    aria-label="全局饱和度缩放"
                    @change="theme.persist()"
                  />
                  <b>{{ Math.round(theme.saturation * 100) }}%</b>
                </label>
                <p class="pm-hint td-note">
                  统一调色：背景 / 组件色调 / 按钮与状态色同时生效，只改浓淡不改明暗（100% = 原始色）
                </p>
              </div>

              <div class="pm-section">
                <div class="pm-section-title">背景样式</div>
                <div class="pm-seg">
                  <button
                    v-for="opt in [
                      { id: 'image', label: '背景图' },
                      { id: 'gradient', label: '渐变色' },
                      { id: 'color', label: '纯色' },
                    ]"
                    :key="opt.id"
                    type="button"
                    :class="{ on: theme.bgStyle === opt.id }"
                    @click="setBgStyle(opt.id)"
                  >
                    {{ opt.label }}
                  </button>
                </div>
              </div>

              <div v-if="theme.bgStyle === 'color'" class="pm-section">
                <label class="pm-section-title">选择颜色</label>
                <div class="pm-color-row">
                  <button
                    class="pm-swatch-btn"
                    type="button"
                    :style="{ background: theme.bgColor }"
                    aria-label="背景纯色（点击打开调色盘）"
                    title="点击选择颜色"
                    @click="openColor('bgColor', '背景颜色')"
                  ></button>
                  <span class="pm-mono">{{ theme.bgColor }}</span>
                </div>
              </div>

              <div v-else-if="theme.bgStyle === 'gradient'" class="pm-section">
                <div class="pm-section-title">渐变配色（三段）</div>
                <div class="pm-grade">
                  <button
                    class="pm-swatch-btn"
                    type="button"
                    :style="{ background: theme.gradFrom }"
                    aria-label="渐变起始色（点击打开调色盘）"
                    title="起始色"
                    @click="openColor('gradFrom', '渐变起始色')"
                  ></button>
                  <button
                    class="pm-swatch-btn"
                    type="button"
                    :style="{ background: theme.gradMid }"
                    aria-label="渐变中段色（点击打开调色盘）"
                    title="中段色"
                    @click="openColor('gradMid', '渐变中段色')"
                  ></button>
                  <button
                    class="pm-swatch-btn"
                    type="button"
                    :style="{ background: theme.gradTo }"
                    aria-label="渐变结束色（点击打开调色盘）"
                    title="结束色"
                    @click="openColor('gradTo', '渐变结束色')"
                  ></button>
                </div>
                <label class="pm-range">
                  <span>角度</span>
                  <input
                    type="range"
                    v-model.number="theme.gradAngle"
                    min="0"
                    max="360"
                    aria-label="渐变角度"
                    @change="theme.persist()"
                  />
                  <b>{{ theme.gradAngle }}°</b>
                </label>
              </div>

              <div v-else class="pm-section">
                <div class="pm-section-title">背景图与透明度</div>
                <div class="td-file-row">
                  <button class="pm-btn" type="button" @click="chooseBgImage">选择本地图片</button>
                  <button
                    v-if="theme.bgImage"
                    class="pm-btn pm-btn-clear"
                    type="button"
                    @click="clearBgImage"
                  >
                    清除背景图
                  </button>
                </div>
                <input
                  ref="bgFileInput"
                  type="file"
                  accept="image/*"
                  class="pm-hidden-input"
                  @change="onBgFile"
                />
                <label class="pm-range">
                  <span>透明度</span>
                  <input
                    type="range"
                    v-model.number="theme.bgOpacity"
                    min="0.05"
                    max="1"
                    step="0.05"
                    aria-label="背景图透明度"
                    @change="theme.persist()"
                  />
                  <b>{{ Math.round(theme.bgOpacity * 100) }}%</b>
                </label>
                <div
                  v-if="theme.bgImage"
                  class="pm-preview"
                  :style="{ backgroundImage: `url(${theme.bgImage})` }"
                ></div>
              </div>
            </div>
          </div>
        </div>

        <div class="pm-actions td-actions">
          <button class="pm-btn" type="button" @click="theme.reset()">恢复默认</button>
          <button
            class="pm-btn"
            type="button"
            :disabled="customFull"
            :title="customFull ? `最多保存 ${MAX_CUSTOM_PRESETS} 个自定义预设，请先删除一个` : '把当前外观存成一套预设'"
            @click="openNaming"
          >
            {{ customFull ? `预设已满（${MAX_CUSTOM_PRESETS}）` : "存为预设" }}
          </button>
          <button class="pm-btn pm-btn-primary" type="button" @click="emit('close')">完成</button>
        </div>

        <!-- 命名浮层：只问一件事（叫什么），所以就地弹一行，不另开二级弹窗 -->
        <div v-if="namingOpen" class="pm-name-mask" @click.self="namingOpen = false">
          <div class="pm-name-box" role="dialog" aria-modal="true" aria-labelledby="pm-name-title">
            <h4 id="pm-name-title">存为预设</h4>
            <p class="pm-name-hint">
              保存当前配色、角度与组件色 · 已存 {{ customPresets.length }} / {{ MAX_CUSTOM_PRESETS }}
            </p>
            <input
              ref="nameInput"
              v-model="nameDraft"
              class="pm-name-input"
              type="text"
              maxlength="12"
              placeholder="给这套外观起个名字"
              aria-label="预设名称"
              @keydown.enter.prevent="saveCustom"
              @keydown.esc.prevent="namingOpen = false"
            />
            <div class="pm-name-foot">
              <button class="pm-btn" type="button" @click="namingOpen = false">取消</button>
              <button class="pm-btn pm-btn-primary" type="button" @click="saveCustom">保存</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <PmColorPicker
      :visible="!!colorTarget"
      :model-value="colorValue"
      :title="colorTarget?.title"
      @update:model-value="commitColor"
      @close="colorTarget = null"
    />
  </teleport>
</template>

<style scoped>
/* ══════════════════════════════════════════════════════════════════════════
   两栏：预览在左（不随设置滚动），设置在右（自己滚）
   ══════════════════════════════════════════════════════════════════════════ */
.pm-dialog.td-dialog {
  width: min(940px, 100%);
  max-height: 88vh;
  padding: 22px 24px 18px;
  display: flex;
  flex-direction: column;
  overflow: hidden; /* 由 .td-scroll 负责滚动，页头与页脚常驻 */
}

.td-head {
  align-items: center;
  margin-bottom: 14px;
  flex: none;
}

.td-head-copy {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}

.td-close {
  width: 30px;
  height: 30px;
  flex: none;
  border-radius: 9px;
  border: 1px solid var(--pm-soft-border);
  background: var(--pm-btn-bg);
  color: var(--pm-label);
  font-size: 17px;
  line-height: 1;
  cursor: pointer;
  transition: background var(--dur-2) var(--ease-out), color var(--dur-2) var(--ease-out);
}
.td-close:hover {
  background: var(--pm-btn-hover);
  color: var(--pm-text);
}

.td-body {
  display: grid;
  grid-template-columns: 300px minmax(0, 1fr);
  gap: 20px;
  min-height: 0;
  flex: 1;
}

/* ── 预览舞台：把当前背景三层原样铺进一个圆角画框 ── */
.td-preview {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.td-stage {
  position: relative;
  border-radius: 16px;
  overflow: hidden;
  border: 1px solid var(--pm-soft-border);
  min-height: 300px;
  /* 预览画框吃掉左栏剩余高度：设置区变长时预览跟着长，不留一大片空白 */
  flex: 1 1 auto;
  isolation: isolate;
}

.td-stage-bg,
.td-stage-img,
.td-stage-scrim {
  position: absolute;
  inset: 0;
  z-index: 0;
}
.td-stage-img {
  background-repeat: no-repeat;
}
.td-stage-scrim {
  z-index: 1;
}

.td-stage-content {
  position: relative;
  z-index: 2;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px;
  height: 100%;
  box-sizing: border-box;
}

.td-stage-top {
  display: flex;
  align-items: baseline;
  gap: 8px;
  color: var(--color-on-bg, var(--pm-text));
}
.td-brand {
  font-size: 14px;
  font-weight: 650;
  letter-spacing: -0.01em;
}
.td-crumb {
  font-size: 11.5px;
  opacity: 0.78;
}

.td-card {
  border-radius: 14px;
  padding: 12px 13px;
  color: var(--color-text, var(--pm-text));
}

.td-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.td-card-head strong {
  font-size: 14px;
  font-weight: 650;
}
.td-chip {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 10.5px;
  background: color-mix(in srgb, var(--color-primary) 14%, transparent);
  color: var(--color-link, var(--color-primary));
  white-space: nowrap;
}
.td-card-text {
  margin: 6px 0 10px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--color-text-2, var(--pm-label));
}
.td-card-actions {
  display: flex;
  gap: 8px;
}
.td-btn {
  display: inline-flex;
  align-items: center;
  height: 28px;
  padding: 0 12px;
  border-radius: 8px;
  font-size: 12px;
  font-weight: 560;
  border: 1px solid color-mix(in srgb, var(--color-text, #fff) 18%, transparent);
  background: color-mix(in srgb, var(--color-text, #fff) 7%, transparent);
  color: var(--color-text, var(--pm-text));
}
.td-btn-primary {
  border-color: transparent;
  background: var(--color-primary);
  color: var(--color-on-primary, #fff);
}

.td-rail {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 8px;
  border-radius: 14px;
  /* 贴底：画框变高时卡片在上、分区列表在下，读起来像一块缩略的界面 */
  margin-top: auto;
  color: var(--color-text-2, var(--pm-label));
}
.td-rail-item {
  display: flex;
  align-items: center;
  height: 28px;
  padding: 0 10px;
  border-radius: 9px;
  font-size: 12px;
}
.td-rail-item.is-active {
  color: var(--color-link, var(--color-primary));
  font-weight: 650;
  background: color-mix(in srgb, var(--color-primary) 13%, transparent);
}

/* ── 读数 ── */
.td-readout {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  margin: 0;
}
.td-readout > div {
  padding: 8px 10px;
  border-radius: 11px;
  border: 1px solid var(--pm-soft-border);
  background: var(--pm-input-bg);
}
.td-readout dt {
  font-size: 10.5px;
  letter-spacing: 0.04em;
  color: var(--pm-label);
}
.td-readout dd {
  margin: 3px 0 0;
  font-size: 13.5px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  color: var(--pm-text);
}
.td-readout dd.is-warn {
  color: var(--color-danger, #d96a6a);
}
.td-readout-note {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--pm-hint);
}

/* ── 右侧设置 ── */
.td-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}

.td-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 6px;
  scrollbar-width: thin;
}

.td-lead {
  margin: 0 0 12px;
  line-height: 1.55;
}
.td-note {
  margin: 6px 0 0;
  line-height: 1.5;
}

.td-file-row {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

/* ── 材质卡：样例 + 名称 + 一句话说明 ── */
.td-mats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.td-mat {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 9px 10px 10px;
  border-radius: 12px;
  border: 1px solid var(--pm-soft-border);
  background: var(--pm-btn-bg);
  color: var(--pm-text);
  text-align: left;
  cursor: pointer;
  transition: border-color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
.td-mat:hover {
  background: var(--pm-btn-hover);
}
.td-mat.on {
  border-color: var(--color-primary);
  box-shadow: inset 0 0 0 1px var(--color-primary);
}
.td-mat-name {
  font-size: 13px;
  font-weight: 650;
}
.td-mat-hint {
  font-size: 11px;
  line-height: 1.45;
  color: var(--pm-label);
}

/* 样例：用纯 CSS 示意三档材质的性格（实心 / 镜面上缘 / 磨砂颗粒） */
.td-mat-sample {
  position: relative;
  height: 34px;
  border-radius: 9px;
  overflow: hidden;
  background: linear-gradient(135deg, #6f7c96, #3a4154 55%, #232838);
}
.td-mat-sample::after {
  content: "";
  position: absolute;
  inset: 6px;
  border-radius: 6px;
}
.td-mat.is-plain .td-mat-sample::after {
  background: rgba(255, 255, 255, 0.14);
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.16);
}
.td-mat.is-liquid .td-mat-sample::after {
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.3), rgba(255, 255, 255, 0.08));
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.7),
    inset 0 -1px 0 rgba(0, 0, 0, 0.3);
}
.td-mat.is-frost .td-mat-sample::after {
  background: rgba(255, 255, 255, 0.22);
  backdrop-filter: blur(6px) saturate(1.4);
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.28);
}

.td-actions {
  flex: none;
  margin-top: 14px;
}

/* ── 窄窗：预览移到上方，设置在下 ── */
@media (max-width: 820px) {
  .pm-dialog.td-dialog {
    width: min(560px, 100%);
    max-height: 92vh;
  }
  .td-body {
    grid-template-columns: minmax(0, 1fr);
    overflow-y: auto;
  }
  .td-stage {
    min-height: 0;
    flex: none;
  }
  .td-scroll {
    overflow: visible;
  }
  .td-mats {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
