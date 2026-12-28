<script setup lang="ts">
import { computed } from "vue";
import { MODULE_SIDEBAR_WIDTHS } from "../../utils/railLayout";
import type { ModuleNavGroup } from "../../utils/moduleNav";
import ModuleSidebar from "./ModuleSidebar.vue";

withDefaults(
  defineProps<{
    title: string;
    description?: string;
    icon: string;
    groups: ModuleNavGroup[];
    defaultTab?: string;
    settingsLabel?: string;
    fillHeight?: boolean;
  }>(),
  {
    description: "",
    defaultTab: "",
    settingsLabel: "",
    fillHeight: false,
  },
);

const collapsed = defineModel<boolean>("collapsed", { default: false });
defineEmits<{ settings: [] }>();

const layoutStyle = computed(() => ({
  "--mws-nav-w": `${
    collapsed.value ? MODULE_SIDEBAR_WIDTHS.collapsed : MODULE_SIDEBAR_WIDTHS.expanded
  }px`,
}));
</script>

<template>
  <div
    class="mws-layout"
    :class="{ 'is-fill': fillHeight, 'is-collapsed': collapsed }"
    :style="layoutStyle"
  >
    <ModuleSidebar
      v-model:collapsed="collapsed"
      :title="title"
      :description="description"
      :icon="icon"
      :groups="groups"
      :default-tab="defaultTab"
      :settings-label="settingsLabel"
      @settings="$emit('settings')"
    />
    <div class="mws-main">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.mws-layout {
  display: grid;
  grid-template-columns: var(--mws-nav-w, 232px) minmax(0, 1fr);
  align-items: start;
  gap: 12px;
  min-width: 0;
  padding: 12px 0 12px 12px;
  box-sizing: border-box;
  transition: grid-template-columns var(--dur-3) var(--ease-both);
}

.mws-layout.is-fill {
  align-items: stretch;
  min-height: 0;
  height: 100%;
}

.mws-layout.is-fill > :deep(.ms-root) {
  position: relative;
  top: auto;
  height: 100%;
  max-height: 100%;
}

.mws-main {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  min-width: 0;
  min-height: 0;
}

.mws-layout.is-fill .mws-main {
  overflow: hidden;
}

@media (max-width: 900px) {
  .mws-layout {
    grid-template-columns: 68px minmax(0, 1fr);
    gap: 8px;
    padding: 10px 0 10px 8px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .mws-layout {
    transition: none;
  }
}
</style>
