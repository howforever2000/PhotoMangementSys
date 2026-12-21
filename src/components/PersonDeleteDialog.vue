<script setup lang="ts">
/**
 * 人物批量删除弹窗（人物列表多选 → 删除人物）
 *
 * 与照片「处理方式」弹窗同一套语言：把两种删除拆开，让用户清楚删的是什么：
 *  - records：仅删除人物记录（登记、人脸归属、相册绑定、头像缓存），照片文件与识别数据保留；
 *  - trash：把人物名下照片移入系统回收站，同时删除人物记录。
 */
import { computed, onMounted, onUnmounted } from "vue";

export type PersonDeleteMode = "records" | "trash";

export interface PersonDeleteTarget {
  id: string;
  name: string;
  photo_count: number;
}

const props = defineProps<{
  /** 待删除人物快照；null = 关闭 */
  persons: PersonDeleteTarget[] | null;
  /** 正在执行（禁用按钮，防重复提交） */
  busy?: boolean;
}>();

const emit = defineEmits<{
  (e: "pick", mode: PersonDeleteMode): void;
  (e: "cancel"): void;
}>();

const count = computed(() => props.persons?.length ?? 0);
/** 所选人物名下照片数之和（仅作提示；同一张合影实际只移入回收站一次） */
const totalPhotos = computed(() =>
  (props.persons ?? []).reduce((n, p) => n + Math.max(0, p.photo_count), 0),
);

function pick(mode: PersonDeleteMode) {
  if (props.busy) return;
  emit("pick", mode);
}

function cancel() {
  if (props.busy) return;
  emit("cancel");
}

/** Esc 关闭（只在打开时挂 document 监听） */
function onKey(e: KeyboardEvent) {
  if (e.key !== "Escape" || !props.persons || props.busy) return;
  e.preventDefault();
  e.stopPropagation();
  emit("cancel");
}
onMounted(() => document.addEventListener("keydown", onKey));
onUnmounted(() => document.removeEventListener("keydown", onKey));
</script>

<template>
  <Teleport to="body">
    <div v-if="persons && persons.length" class="pdd-mask" @click.self="cancel">
      <div class="pdd-dialog" role="dialog" aria-modal="true" aria-label="删除人物">
        <h4 class="pdd-title">删除所选人物（{{ count }} 位）</h4>
        <p class="pdd-tip">先确认删到哪一层：「仅删人物记录」不碰照片文件；「移入回收站」会连照片一起删。</p>

        <div class="pdd-names" :title="persons.map((p) => p.name).join('、')">
          <span v-for="p in persons" :key="p.id" class="pdd-chip">{{ p.name }} · {{ p.photo_count }} 张</span>
        </div>

        <button class="pdd-opt" :disabled="busy" @click="pick('records')">
          <b>🧹 仅删除人物记录</b>
          <span>只删除这些人物的登记、人脸归属、相册绑定与头像缓存；照片文件与照片识别数据全部保留，之后重新扫描可再次识别人物。</span>
        </button>

        <button class="pdd-opt pdd-opt-danger" :disabled="busy" @click="pick('trash')">
          <b>🗑 删除人物并把照片移入回收站</b>
          <span>把这些人物的全部照片（合计约 {{ totalPhotos }} 张，同一张合影只处理一次）移入系统回收站，可在回收站找回；同时删除人物记录。合影里的其他人物也会一并失去这些照片。</span>
        </button>

        <button class="btn pdd-cancel" :disabled="busy" @click="cancel">
          {{ busy ? "处理中…" : "取消" }}
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.pdd-mask {
  position: fixed;
  inset: 0;
  z-index: 1250;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
}
.pdd-dialog {
  width: min(460px, 92vw);
  max-height: 86vh;
  overflow-y: auto;
  border-radius: 14px;
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  box-shadow: 0 16px 40px rgba(0, 0, 0, 0.28);
  /* 底色与字色必须取同一套令牌（同 PhotoDeleteDialog）：避免浅背景 + 深色模式撞色 */
  background: var(--popup-bg, #ffffff);
  color: var(--popup-fg, #1f2733);
}
.pdd-title {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
}
.pdd-tip {
  margin: -4px 0 2px;
  font-size: 12px;
  opacity: 0.65;
  line-height: 1.5;
}
.pdd-names {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  max-height: 88px;
  overflow-y: auto;
  padding: 2px 0;
}
.pdd-chip {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(127, 127, 127, 0.14);
  white-space: nowrap;
}
.pdd-opt {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid rgba(127, 127, 127, 0.32);
  background: transparent;
  color: inherit;
  cursor: pointer;
  text-align: left;
  transition: border-color var(--dur-2), background var(--dur-2);
}
.pdd-opt:hover:not(:disabled) {
  border-color: rgba(106, 141, 240, 0.75);
  background: rgba(106, 141, 240, 0.08);
}
.pdd-opt-danger:hover:not(:disabled) {
  border-color: color-mix(in srgb, var(--color-danger) 75%, transparent);
  background: color-mix(in srgb, var(--color-danger) 8%, transparent);
}
.pdd-opt span {
  font-size: 12px;
  opacity: 0.65;
  line-height: 1.5;
}
.pdd-opt:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.pdd-cancel {
  align-self: flex-end;
}
</style>
