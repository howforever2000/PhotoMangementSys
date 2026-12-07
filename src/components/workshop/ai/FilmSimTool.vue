<script setup lang="ts">
/**
 * 胶片模拟（FEAT-163 → 2026-12-07 重做）
 *
 * 界面只暴露两件事：**风格** 与 **强度**。
 * 风格内部怎么调色（色相分区、彩度表、分色调、串色、肤色蒙版、场景收敛、曝光归一力度）
 * 全部在后端 `film_styles.RECIPES` + `film_engine` 里，不做成滑杆 —— 那是「风味细节」，
 * 交给用户调只会调出四不像，而且每多一个滑杆就多一条与后端漂移的路径。
 *
 * 老 .cube 风格（provia / velvia / … / kodak_2383）不再出现在下拉里，
 * 但后端仍然认这些 id：历史产物名与老配方里写死了它们。
 */
import { computed, onMounted, ref, toRef, watch } from "vue";
import { useAiStudioStore } from "../../../stores/aiStudio";
import { useNotify } from "../../../composables/useNotify";
import { useRememberedParams } from "../../../composables/useRememberedParams";
import { dirName, joinPath } from "../../../utils/pathParts";
import type { LocalLutEntry } from "../../../types/ai";
import OutputDirField from "./OutputDirField.vue";
import AiResultPanel from "./AiResultPanel.vue";

const props = defineProps<{ paths: string[] }>();
const store = useAiStudioStore();
const notify = useNotify();

const luts = ref<LocalLutEntry[]>([]);
/** 只渲染新版自适应风格；老风格带 `legacy: true`，这里过滤掉。 */
const styles = computed(() => luts.value.filter((l) => !l.legacy));
/**
 * 参数跨会话记住：只有风格与强度两项。
 * `lut` 的合法性由下面 onMounted 的风格列表兜底（记的档案已下架就回落第一款）。
 */
const { params: remembered, resetToDefault } = useRememberedParams(
  "film_sim",
  { lut: "provia_base", strength: 100 },
  { clamp: { strength: [0, 100] } },
);
const lut = toRef(remembered, "lut");
const strength = toRef(remembered, "strength");
const outputDir = ref("");
const outputTouched = ref(false);

const selected = computed(() => styles.value.find((l) => l.id === lut.value));

onMounted(async () => {
  try {
    const st = await store.localModels();
    luts.value = st.luts;
    if (styles.value.length && !styles.value.some((l) => l.id === lut.value)) {
      lut.value = styles.value[0].id;
    }
  } catch {
    /* 状态拿不到时不阻塞：后端仍会按 id 校验 */
  }
});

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

const job = computed(() => store.jobOfTool("film_sim"));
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
      tool: "film_sim",
      paths: props.paths,
      prompt: "",
      outputDir: outputDir.value,
      options: {
        lut: lut.value,
        // 引擎由后端按 id 判定（有 .cube 走老路径，新风格走参数化引擎）
        engine: "auto",
        strength: strength.value / 100,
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
  const id = store.activeJobId("film_sim");
  if (id) await store.cancel(id);
}
</script>

<template>
  <section class="ai-tool">
    <div class="ai-panel">
      <div class="ai-field">
        <label class="ai-label">风格</label>
        <div class="ai-row">
          <select v-model="lut" class="ai-sel" :disabled="busy">
            <option v-for="l in styles" :key="l.id" :value="l.id">{{ l.name }}</option>
            <option v-if="!styles.length" value="provia_base">富士自然</option>
          </select>
        </div>
        <p v-if="selected?.subtitle" class="ai-note" style="margin-top: 6px">
          {{ selected.subtitle }}
        </p>
        <p v-if="selected?.scene" class="ai-note" style="margin-top: 6px">
          {{ selected.scene }}<template v-if="selected.why"> · {{ selected.why }}</template>
        </p>
      </div>

      <div class="ai-field">
        <label class="ai-label">强度 {{ strength }}%</label>
        <input v-model.number="strength" type="range" min="0" max="100" :disabled="busy" />
      </div>
    </div>

    <div class="ai-panel" style="margin-top: 12px">
      <OutputDirField :output-dir="outputDir" :disabled="busy" @update:output-dir="onDir" />
    </div>

    <p class="ai-note ai-note-block">
      5 套风格都按<strong>照片自身的影调</strong>渲染（读场景统计 → 只补色偏 → 轻曝光归一），
      并带<strong>肤色蒙版</strong>：脸的色相与彩度基本不动。风格内部的风味参数都在后端，
      这里只给风格与强度。全程本机，照片不上传，输出为新 JPG。
    </p>

    <div class="ai-actions">
      <button class="ai-run" type="button" :disabled="!canRun" @click="run">
        {{ busy ? "处理中…" : `开始模拟（${paths.length} 张）` }}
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
