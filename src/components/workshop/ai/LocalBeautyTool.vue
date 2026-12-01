<script setup lang="ts">
/**
 * 本地美颜 · 分区磨皮（FEAT-165）
 * SCRFD 找人脸 → BiSeNet 分区 → 只磨皮肤 → 羽化贴回。五官/头发/背景像素不动。
 * 纯本机、零费用；需要本地人脸解析模型（应用内下载）。
 */
import { computed, ref, toRef, watch } from "vue";
import { useAiStudioStore } from "../../../stores/aiStudio";
import { useNotify } from "../../../composables/useNotify";
import { useRememberedParams } from "../../../composables/useRememberedParams";
import { dirName, joinPath } from "../../../utils/pathParts";
import { LOCAL_BEAUTY_LEVELS, SKIN_PRESETS } from "../../../utils/aiPresets";
import OutputDirField from "./OutputDirField.vue";
import LocalModelHint from "./LocalModelHint.vue";
import AiResultPanel from "./AiResultPanel.vue";

const props = defineProps<{ paths: string[] }>();
const store = useAiStudioStore();
const notify = useNotify();

/** 档位 + 保留皮肤质感跨会话记住；肤色按「中性档不记」的口径排除（见 toolParamsMemory 白名单） */
const { params: remembered, resetToDefault } = useRememberedParams(
  "local_beauty",
  { level: "0.6", texture: 35 },
  {
    clamp: { texture: [0, 90] },
    allowed: { level: LOCAL_BEAUTY_LEVELS.map((s) => s.value) },
  },
);
const level = toRef(remembered, "level");
const texture = toRef(remembered, "texture");
const skin = ref("natural");
const outputDir = ref("");
const outputTouched = ref(false);

const skinPreset = computed(
  () => SKIN_PRESETS.find((s) => s.value === skin.value) ?? SKIN_PRESETS[1],
);

watch(
  () => props.paths,
  (paths) => {
    if (outputTouched.value) return;
    const first = paths[0];
    const dir = first ? dirName(first) : "";
    outputDir.value = dir ? joinPath(dir, "_ai") : "";
  },
  { immediate: true },
);

const job = computed(() => store.jobOfTool("local_beauty"));
const busy = computed(
  () => !!job.value && (job.value.status === "queued" || job.value.status === "running"),
);
const canRun = computed(() => props.paths.length > 0 && !busy.value);

async function run() {
  if (!outputDir.value) {
    notify.warning("还没有输出目录", "先选择结果要放在哪个文件夹");
    return;
  }
  try {
    await store.run({
      tool: "local_beauty",
      paths: props.paths,
      prompt: "",
      outputDir: outputDir.value,
      options: {
        strength: Number(level.value) || 0.6,
        texture: texture.value / 100,
        ...skinPreset.value.params,
      },
    });
  } catch (e) {
    notify.error("提交失败", String(e));
  }
}

function onDir(v: string) {
  outputTouched.value = true;
  outputDir.value = v;
}

async function onCancel() {
  const id = store.activeJobId("local_beauty");
  if (id) await store.cancel(id);
}
</script>

<template>
  <section class="ai-tool">
    <div class="ai-panel">
      <div class="ai-field">
        <label class="ai-label">磨皮力度</label>
        <div class="ai-seg">
          <button
            v-for="s in LOCAL_BEAUTY_LEVELS"
            :key="s.value"
            type="button"
            class="ai-seg-btn"
            :class="{ on: level === s.value }"
            :disabled="busy"
            @click="level = s.value"
          >
            {{ s.label }}
          </button>
        </div>
      </div>

      <div class="ai-field">
        <label class="ai-label">保留皮肤质感 {{ texture }}%</label>
        <input v-model.number="texture" type="range" min="0" max="90" :disabled="busy" />
        <p class="ai-note" style="margin: 4px 0 0">
          越高越接近原皮肤纹理（毛孔感更清晰）；调到 0 会明显「塑料脸」，不建议。默认会先祛痘、去红印，不需要单独开关。
        </p>
      </div>

      <div class="ai-field">
        <label class="ai-label">肤色</label>
        <div class="ai-seg">
          <button
            v-for="s in SKIN_PRESETS"
            :key="s.value"
            type="button"
            class="ai-seg-btn"
            :class="{ on: skin === s.value }"
            :disabled="busy"
            @click="skin = s.value"
          >
            {{ s.label }}
          </button>
        </div>
        <p class="ai-note" style="margin: 4px 0 0">
          以原图肤色为基准：先把滤镜/调色带偏的肤色拉回来，再按档位提亮与加苹果肌血色；逐脸按发长收敛（长发连嫩红一起生效，其余只去掉嫩红、白度照档位）。只改皮肤区（含鼻部），五官与背景不动。
        </p>
      </div>
    </div>

    <div class="ai-panel" style="margin-top: 12px">
      <LocalModelHint :ids="['face_parsing_r34']" />
    </div>

    <div class="ai-panel" style="margin-top: 12px">
      <OutputDirField :output-dir="outputDir" :disabled="busy" @update:output-dir="onDir" />
    </div>

    <p class="ai-note ai-note-block">
      默认先祛痘去红印、再磨皮并回注毛孔质感；
      只对识别出的皮肤区域做柔化，五官、头发、衣物与背景像素原样保留，分辨率不变；
      全程本机完成；输出为新 JPG，不覆盖原图。未检出人脸的照片会原样输出并提示。
    </p>

    <div class="ai-actions">
      <button class="ai-run" type="button" :disabled="!canRun" @click="run">
        开始美颜（{{ paths.length }} 张）
      </button>
      <button
        class="ai-ghost"
        type="button"
        :disabled="busy"
        title="只把本工具的参数恢复成默认值，不影响其它工具"
        @click="resetToDefault"
      >
        恢复默认参数
      </button>
    </div>

    <AiResultPanel :job="job" @cancel="onCancel" />
  </section>
</template>
