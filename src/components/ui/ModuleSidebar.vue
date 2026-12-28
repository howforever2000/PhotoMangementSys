<script setup lang="ts">
import { ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import type { ModuleNavGroup, ModuleNavItem } from "../../utils/moduleNav";
import { isModuleNavTargetActive } from "../../utils/moduleNav";
import { trace } from "../../utils/trace";
import WorkspaceIcon from "./WorkspaceIcon.vue";

const props = withDefaults(
  defineProps<{
    title: string;
    description?: string;
    icon: string;
    groups: ModuleNavGroup[];
    defaultTab?: string;
    settingsLabel?: string;
  }>(),
  { description: "", defaultTab: "", settingsLabel: "" },
);

const collapsed = defineModel<boolean>("collapsed", { default: false });
const emit = defineEmits<{ settings: [] }>();

const route = useRoute();
const router = useRouter();

const navigateTo = trace("ModuleSidebar.navigate", (to: string) => {
  const target = router.resolve(to);
  const action =
    target.path === route.path && target.fullPath !== route.fullPath
      ? router.replace(to)
      : target.fullPath === route.fullPath
        ? Promise.resolve()
        : router.push(to);
  action.catch((err) => {
    console.error("[ModuleSidebar] 导航失败:", to, err);
  });
});

function activate(item: ModuleNavItem) {
  navigateTo(item.to);
}

function isActive(item: ModuleNavItem): boolean {
  return isModuleNavTargetActive(
    item.to,
    route.path,
    route.query.tab,
    props.defaultTab,
  );
}

/* ---------------- 键盘导航（2026-12 交互优化） ----------------
   分区按钮是普通 button：Tab 能进，但要在 8~10 项之间按十几次 Tab 才到下一个分区。
   这里加 ↑/↓/Home/End 在分区之间移动焦点，Enter / 空格仍由按钮自己处理。 */
const navEl = ref<HTMLElement | null>(null);

function onNavKey(e: KeyboardEvent) {
  if (e.key !== "ArrowDown" && e.key !== "ArrowUp" && e.key !== "Home" && e.key !== "End") return;
  const el = navEl.value;
  if (!el) return;
  const items = Array.from(el.querySelectorAll<HTMLButtonElement>(".ms-item"));
  if (!items.length) return;
  const cur = items.indexOf(document.activeElement as HTMLButtonElement);
  let next: number;
  if (e.key === "ArrowDown") next = cur < 0 ? 0 : (cur + 1) % items.length;
  else if (e.key === "ArrowUp") next = cur <= 0 ? items.length - 1 : cur - 1;
  else if (e.key === "Home") next = 0;
  else next = items.length - 1;
  e.preventDefault();
  items[next]?.focus();
}
</script>

<template>
  <aside
    v-glass
    class="ms-root"
    :class="{ 'is-collapsed': collapsed }"
    :aria-label="`${title}内部导航`"
  >
    <div class="module-sidebar-veil" aria-hidden="true"></div>
    <div class="ms-head">
      <div class="ms-head-top">
        <span class="ms-module-mark" aria-hidden="true">
          <WorkspaceIcon :name="icon" :size="21" />
        </span>
        <div class="ms-head-copy">
          <strong>{{ title }}</strong>
          <p v-if="description">{{ description }}</p>
        </div>
        <button
          type="button"
          class="ms-collapse"
          :aria-label="collapsed ? `展开${title}导航` : `收起${title}导航`"
          :aria-expanded="!collapsed"
          :title="collapsed ? '展开侧边栏' : '收起侧边栏，把宽度还给工作区'"
          @click="collapsed = !collapsed"
        >
          <WorkspaceIcon
            :name="collapsed ? 'chevron-right' : 'chevron-left'"
            :size="16"
          />
        </button>
      </div>

      <button
        type="button"
        class="ms-home"
        title="返回主页（切换其他大组件）"
        @click="router.push('/home')"
      >
        <WorkspaceIcon name="arrow-left" :size="15" />
        <span class="ms-home-label">返回主页</span>
      </button>
    </div>

    <nav ref="navEl" class="ms-nav" :aria-label="`${title}功能分区`" @keydown="onNavKey">
      <section v-for="group in groups" :key="group.label" class="ms-group">
        <h2 class="ms-group-label">{{ group.label }}</h2>
        <button
          v-for="item in group.items"
          :key="item.key"
          type="button"
          class="ms-item"
          :class="{ 'is-active': isActive(item) }"
          :aria-current="isActive(item) ? 'page' : undefined"
          :title="collapsed ? item.label : undefined"
          @click="activate(item)"
        >
          <span class="ms-item-ico" aria-hidden="true">
            <WorkspaceIcon :name="item.icon" :size="17" />
          </span>
          <span class="ms-item-label">{{ item.label }}</span>
          <span v-if="item.count !== undefined" class="ms-count">{{ item.count }}</span>
        </button>
      </section>
    </nav>

    <div v-if="settingsLabel" class="ms-foot">
      <button
        type="button"
        class="ms-settings"
        :title="settingsLabel"
        @click="emit('settings')"
      >
        <WorkspaceIcon name="settings" :size="17" />
        <span class="ms-foot-label">{{ settingsLabel }}</span>
      </button>
    </div>
  </aside>
</template>

<style scoped>
.ms-root {
  /* 材质填充、模糊、描边/光学与阴影全部由根上的 v-glass (.m-glass) 下发 */
  position: sticky;
  top: 66px;
  align-self: start;
  display: flex;
  flex-direction: column;
  width: 100%;
  height: calc(100vh - 78px);
  box-sizing: border-box;
  padding: 16px 12px;
  border-radius: 18px;
  overflow: hidden;
  color: var(--fg);
}

.ms-head {
  flex: none;
  padding: 0 4px 14px;
  border-bottom: 1px solid var(--rule);
}

.ms-head-top {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  min-width: 0;
}

.ms-module-mark {
  display: grid;
  place-items: center;
  width: 40px;
  height: 40px;
  flex: none;
  border-radius: 13px;
  color: var(--color-link, var(--c-accent));
  background-color: color-mix(in srgb, var(--color-primary) 12%, transparent);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--color-primary) 16%, transparent);
}

.ms-head-copy {
  min-width: 0;
  flex: 1;
}

.ms-head-copy strong {
  display: block;
  font-size: 15px;
  line-height: 1.35;
  font-weight: 650;
  letter-spacing: -0.01em;
  color: var(--fg);
}

.ms-head-copy p {
  margin: 5px 0 0;
  font-size: 11px;
  line-height: 1.45;
  color: var(--fg-2);
}

.ms-collapse {
  display: grid;
  place-items: center;
  width: 34px;
  height: 34px;
  flex: none;
  margin: -3px -3px 0 0;
  padding: 0;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--fg-2);
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background-color var(--dur-2) var(--ease-out);
}

.ms-collapse:hover {
  color: var(--fg);
  background-color: var(--hover);
}

.ms-home {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  height: 32px;
  margin-top: 12px;
  padding: 0 9px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--fg-2);
  font-size: 11.5px;
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background-color var(--dur-2) var(--ease-out);
}

.ms-home:hover {
  color: var(--fg);
  background-color: var(--hover);
}

.ms-nav {
  flex: 1;
  min-height: 0;
  margin: 6px -4px 0;
  padding: 4px;
  overflow-x: hidden;
  overflow-y: auto;
  scrollbar-width: thin;
  scrollbar-color: var(--ctrl-line) transparent;
}

.ms-group + .ms-group {
  margin-top: 18px;
}

.ms-group-label {
  margin: 0 0 6px;
  padding: 0 8px;
  font-size: 10.5px;
  line-height: 1.4;
  font-weight: 600;
  letter-spacing: 0.08em;
  color: var(--fg-2);
}

.ms-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 40px;
  margin: 3px 0;
  padding: 0 10px;
  border: 1px solid transparent;
  border-radius: 11px;
  background: transparent;
  color: var(--fg-2);
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    background-color var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out);
}

.ms-item:hover {
  color: var(--fg);
  background-color: var(--hover);
}

.ms-item.is-active {
  color: var(--color-link, var(--c-accent));
  font-weight: 650;
  background-color: color-mix(in srgb, var(--color-primary) 13%, transparent);
  border-color: color-mix(in srgb, var(--color-primary) 18%, transparent);
}

.ms-item-ico {
  display: grid;
  place-items: center;
  width: 19px;
  flex: none;
}

.ms-item-label {
  min-width: 0;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ms-count {
  flex: none;
  padding: 2px 6px;
  border-radius: 999px;
  font-size: 10px;
  font-variant-numeric: tabular-nums;
  background-color: var(--hover);
  color: var(--fg-2);
}

.ms-item.is-active .ms-count {
  color: var(--color-link, var(--c-accent));
  background-color: color-mix(in srgb, var(--color-primary) 14%, transparent);
}

.ms-foot {
  flex: none;
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--rule);
}

.ms-settings {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 40px;
  padding: 0 10px;
  border: 1px solid var(--rule);
  border-radius: 11px;
  background: transparent;
  color: var(--fg-2);
  font-size: 12px;
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background-color var(--dur-2) var(--ease-out);
}

.ms-settings:hover {
  color: var(--fg);
  background-color: var(--hover);
}

.ms-collapse:focus-visible,
.ms-home:focus-visible,
.ms-item:focus-visible,
.ms-settings:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
}

/* 收起态：图标轨仍可完整切换分区 */
.ms-root.is-collapsed {
  padding: 16px 8px 12px;
}

.ms-root.is-collapsed .ms-head {
  padding: 0 0 10px;
}

.ms-root.is-collapsed .ms-head-top {
  flex-direction: column;
  align-items: center;
  gap: 8px;
}

.ms-root.is-collapsed .ms-module-mark {
  width: 38px;
  height: 38px;
}

.ms-root.is-collapsed .ms-head-copy,
.ms-root.is-collapsed .ms-group-label,
.ms-root.is-collapsed .ms-item-label,
.ms-root.is-collapsed .ms-count,
.ms-root.is-collapsed .ms-home-label,
.ms-root.is-collapsed .ms-foot-label {
  display: none;
}

.ms-root.is-collapsed .ms-collapse {
  margin: 0;
  width: 44px;
  height: 40px;
}

.ms-root.is-collapsed .ms-home,
.ms-root.is-collapsed .ms-item,
.ms-root.is-collapsed .ms-settings {
  justify-content: center;
  width: 44px;
  min-height: 44px;
  height: 44px;
  margin: 3px auto;
  padding: 0;
}

.ms-root.is-collapsed .ms-home {
  margin-top: 8px;
}

.ms-root.is-collapsed .ms-group + .ms-group {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--rule);
}

@media (max-width: 900px) {
  .ms-root {
    padding: 14px 6px 10px;
  }
  .ms-head {
    padding: 0 0 10px;
  }
  .ms-head-top {
    justify-content: center;
  }
  .ms-collapse,
  .ms-head-copy,
  .ms-group-label,
  .ms-item-label,
  .ms-count,
  .ms-home-label,
  .ms-foot-label {
    display: none;
  }
  .ms-module-mark {
    width: 38px;
    height: 38px;
  }
  .ms-home,
  .ms-item,
  .ms-settings {
    justify-content: center;
    width: 44px;
    min-height: 44px;
    height: 44px;
    margin: 3px auto;
    padding: 0;
  }
  .ms-home {
    margin-top: 8px;
  }
  .ms-group + .ms-group {
    margin-top: 10px;
    padding-top: 8px;
    border-top: 1px solid var(--rule);
  }
}

@media (prefers-reduced-motion: reduce) {
  .ms-item,
  .ms-home,
  .ms-settings,
  .ms-collapse {
    transition: none;
  }
}
</style>

<style scoped>
/* 材质卡面上的文字一律用组件语境令牌（--color-text*），不用壁纸阅读层 --fg-2 */
.ms-root {
  isolation: isolate;
  color: var(--color-text, var(--fg));
}
.ms-root > :not(.module-sidebar-veil) {
  position: relative;
  z-index: 1;
}
.ms-head-copy strong,
.ms-item.is-active {
  color: var(--color-text, var(--fg));
}
.ms-item.is-active {
  color: var(--color-link, var(--c-accent));
}
.ms-head-copy p,
.ms-collapse,
.ms-home,
.ms-group-label,
.ms-item,
.ms-count,
.ms-settings {
  color: var(--color-text-2, var(--color-text));
}
.ms-collapse:hover,
.ms-home:hover,
.ms-item:hover:not(.is-active),
.ms-settings:hover {
  color: var(--color-text, var(--fg));
}
.ms-item.is-active .ms-count {
  color: var(--color-link, var(--c-accent));
}
</style>
