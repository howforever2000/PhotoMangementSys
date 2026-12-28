<script setup lang="ts">
/**
 * AppHeader —— 大组件内部导航条（FEAT-106 重做）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 结构
 * ──────────────────────────────────────────────────────────────────────────
 *   [← 主页] [图标][组件名 · 读数] │ 分区1 分区2 分区3 …              [搜索] [头像]
 *
 * 这条栏**不跨大组件**。它上面每一项都属于"当前这个大组件"内部的功能分区。
 * 跨大组件的入口只有一个地方：Home 的四张卡（点「← 主页」回去换）。
 *
 * 演进记录（很重要，避免再走回头路）：
 *   第 1 版 NAV = 相册/时间线/人物/地点/语义 —— 后四项是 /smart 内部的 tab，
 *            却和"相册"平起平坐，层级错位。
 *   第 2 版把导航整条删掉，只留「← 主页 + 模块名」—— 矫枉过正：
 *            大组件内部确实需要一条常驻的分区导航。
 *   第 3 版（FEAT-105）栏内 = **本组件内部的分区**，由每个页面通过 `tabs` 传入。
 *   第 4 版（现在，FEAT-106）：版式重做为**一块独立的磨砂玻璃板**，
 *            悬在页面底之上、与内容区有明确的厚度差（见下方玻璃说明）。
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 玻璃：这条栏是**浮在内容之上**的一层，所以用 --glass-*（浮层玻璃）
 * ──────────────────────────────────────────────────────────────────────────
 * 语义约束（比数值更重要）：--glass-* 只允许被「浮在内容之上」的层消费。
 * 面板/卡片用 --panel-glass-*（墙板玻璃），两者刻意不合并：
 * 一个是"浮起来的工具条"，一个是"墙上的板"。
 *
 * 模糊度要克制（18px）：顶栏后面滚过的是正文，糊到看不清就失去导航可读性。
 * ══════════════════════════════════════════════════════════════════════════
 */
import { computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import { useAuthStore } from "../../stores/auth";
import { useUiStore } from "../../stores/ui";
import type { HeaderTab } from "../../types/ui";
import WorkspaceIcon from "./WorkspaceIcon.vue";

const props = withDefaults(
  defineProps<{
    /** 大组件名（如「相册管理」） */
    title?: string;
    /** 组件 emoji */
    icon?: string;
    /** 一行读数 */
    meta?: string;
    /** 组件内部的分区（不传则不渲染导航区，用于登录页等独立壳） */
    tabs?: HeaderTab[];
    /** 当前激活分区的 key（状态型） */
    active?: string;
    /** 紧凑高度 */
    compact?: boolean;
  }>(),
  { title: "", icon: "", meta: "", tabs: () => [], active: "", compact: false },
);

const emit = defineEmits<{ pick: [key: string] }>();

const router = useRouter();
const route = useRoute();
const auth = useAuthStore();
const ui = useUiStore();
const username = computed(() => auth.user?.username ?? "");

/** 四个主模块统一使用线性图标，避免彩色 emoji 破坏参考稿的克制感 */
const moduleIconName = computed(() => {
  const map: Record<string, string> = {
    智慧相册: "smart",
    图片扫描: "scan",
    扫描入库: "scan",
    创意工坊: "workshop",
    相册管理: "album",
  };
  return map[props.title] ?? "";
});

/**
 * 路由型 tab 是否处于选中态。
 *
 * 为什么不能直接写 `$route.path === t.to`：
 *   内容分类与人物、地点都住在 /smart 上，靠 `?tab=` 区分 ——
 *   它们的 `to` 是 "/smart?tab=category" 这种**带 query 的字符串**，
 *   而 `$route.path` 永远只是 "/smart"，两者永远不会相等，
 *   结果就是这两个 tab 永远不高亮（用户不知道自己在哪一块）。
 *
 * 现在：分别比较 path 与 tab query；
 *   缺省 tab 视为该页的**第一个** tab（/smart 默认就是全局概览，FEAT-110）——
 *   否则从 Home 直接进 /smart 时导航栏会一个高亮都没有。
 */
function isTabOn(to?: string): boolean {
  if (!to) return false;
  const target = router.resolve(to);
  if (target.path !== route.path) return false;
  const want = target.query.tab;
  const cur = route.query.tab;
  if (want === undefined) return cur === undefined || cur === "";
  // /smart 不带 tab 时默认落在全局概览上
  if (cur === undefined || cur === "") return want === "overview";
  return cur === want;
}
</script>

<template>
  <header class="mh" :class="{ 'mh-compact': compact }">
    <div class="mh-inner">
      <!-- 唯一出口：回 Home 换大组件（这不是导航项，是"退出本组件"） -->
      <button class="mh-back" type="button" title="回到主页（切换其他组件）" @click="router.push('/home')">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <path d="M15 5l-7 7 7 7" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
        <span>主页</span>
      </button>

      <!-- 组件名：图标 + 名字 + 读数，三者读成一块 -->
      <div class="mh-name">
        <span v-if="moduleIconName || icon" class="mh-ico-box" aria-hidden="true">
          <WorkspaceIcon v-if="moduleIconName" :name="moduleIconName" :size="17" />
          <span v-else class="mh-emo">{{ icon }}</span>
        </span>
        <span class="mh-title">{{ title || "相册" }}</span>
        <span v-if="meta" class="mh-meta">{{ meta }}</span>
      </div>

      <!-- 组件内部分区导航：每一项都属于本组件 -->
      <nav v-if="tabs.length" class="mh-nav" aria-label="组件内分区">
        <template v-for="t in tabs" :key="t.key || t.label">
          <RouterLink v-if="t.to && !t.disabled" :to="t.to" class="mh-nav-item" :class="{ on: isTabOn(t.to) }">
            {{ t.label }}
            <span v-if="t.count !== undefined && t.count !== ''" class="mh-nav-n">{{ t.count }}</span>
          </RouterLink>
          <button
            v-else
            type="button"
            class="mh-nav-item"
            :class="{ on: !!t.key && t.key === props.active, off: t.disabled }"
            :disabled="t.disabled"
            :title="t.disabled ? t.why : undefined"
            @click="!t.disabled && t.key && emit('pick', t.key)"
          >
            {{ t.label }}
            <span v-if="t.count !== undefined && t.count !== ''" class="mh-nav-n">{{ t.count }}</span>
          </button>
        </template>
      </nav>

      <div class="mh-sp"></div>

      <button class="mh-search" type="button" title="命令面板（Ctrl+K）" @click="ui.openPalette()">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <circle cx="11" cy="11" r="6.5" stroke="currentColor" stroke-width="2" />
          <path d="M16 16l4.5 4.5" stroke="currentColor" stroke-width="2" stroke-linecap="round" />
        </svg>
        <span class="mh-search-txt">搜索 / 命令</span>
        <kbd class="mh-search-kbd">⌘K</kbd>
      </button>

      <!-- 2026-12：主题入口进顶栏 —— 以前换材质/配色只能回主页 -->
      <button class="mh-icon-btn" type="button" title="主题 / 皮肤设置" aria-label="主题 / 皮肤设置" @click="ui.openTheme()">
        <WorkspaceIcon name="palette" :size="16" />
      </button>

      <button
        v-if="username"
        class="mh-user"
        type="button"
        :title="`${username} · 账户设置`"
        @click="router.push('/home')"
      >
        <WorkspaceIcon name="user" :size="14" />
      </button>
    </div>
  </header>
</template>

<style scoped>
/* ══════════════════════════════════════════════════════════════════════════
   顶栏 = 一块浮在页面之上的磨砂玻璃板
   ──────────────────────────────────────────────────────────────────────────
   关键认知（FEAT-106）：顶栏**不是**"页面底色 + 一条线"，而是一块**板**。
   之前它是页面底色 + 发丝线，内容从下方滚过时两者糊在一起 —— 读不出厚度。
   现在板有明确的边界：
     · 板体（玻璃填充 + 模糊）
     · 板的底缘（一条暗壁 = 厚度读数）
     · 板下的柔光（悬浮感）
   板与内容之间还留了 10px 的空气（--mh-gap），让内容从板下穿过而不是贴着。
   ══════════════════════════════════════════════════════════════════════════ */
/* ══════════════════════════════════════════════════════════════════════════
   FEAT-115：顶栏 = 一条**带**，不是一块**板**
   ──────────────────────────────────────────────────────────────────────────
   改前（FEAT-106/108）：一块浮起的磨砂玻璃板（52px 高、圆角 12、填充 .62、
       模糊 18px、上缘镜面 + 下缘暗壁 + 外投影），且外面留 10px 空气。
       结果：板与内容之间那条 10px 的缝，读起来像"两个窗口叠在一起"；
       而且一屏里它是最亮的一块玻璃，把注意力从内容抢走。

   改后：一条 54px 的横向带，**只有下缘一根发丝线**。
       · 没有缝 —— 内容从带下穿过，读成"一个页面"
       · 没有填充 —— 带体只是极淡的一层渐变（滚动时才看得出与内容分离）
       · 没有模糊 —— 后面滚过的是正文，糊掉反而降低可读性
       · --float-* 令牌仍然有效，但**顶栏不再消费它**（搜索胶囊 / 弹窗 /
         右键菜单还在用）。别以为这里漏改了。
   ══════════════════════════════════════════════════════════════════════════ */
.mh {
  position: sticky;
  top: 0;
  z-index: var(--z-sticky);
  height: 54px;
  padding: 0 var(--sp-8);
  border-bottom: 1px solid var(--rule);
  /* 极淡一层：让顶栏在滚动时与内容分开；不是玻璃，只是"上浮一点" */
  background: linear-gradient(180deg, var(--hover), transparent);
}
/* 浅底上反过来：用一点白把带体提亮（浅底的"上浮"方向是更亮，不是更暗） */
body:not(.theme-dark) .mh {
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.5), transparent);
}

.mh-inner {
  display: flex;
  align-items: center;
  gap: 14px;
  height: 53px;
  padding: 0;
  background: none;
  border: none;
  box-shadow: none;
}

/* 紧凑模式：带矮 6px（内容多的页面用） */
.mh-compact .mh-inner {
  height: 47px;
}

/* —— 返回主页 —— */
.mh-back {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 10px 0 8px;
  border-radius: 7px;
  border: none;
  background: none;
  box-shadow: inset 0 0 0 1px var(--c-rule);
  font-size: 11.5px;
  color: var(--fg-2);
  cursor: pointer;
  flex-shrink: 0;
  transition: color var(--dur-2) var(--ease-out), box-shadow var(--dur-2) var(--ease-out);
}
.mh-back:hover {
  color: var(--fg);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--c-accent) 45%, transparent);
}

/* —— 组件名 —— */
.mh-name {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
  flex-shrink: 0;
}
.mh-ico-box {
  align-self: center;
  display: inline-grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border-radius: 10px;
  flex: none;
  color: var(--color-link, var(--c-accent));
  background-color: color-mix(in srgb, var(--color-primary) 11%, transparent);
}
.mh-emo {
  font-size: 15px;
  line-height: 1;
  filter: saturate(0.78);
}
.mh-title {
  font-size: var(--fs-head);
  font-weight: var(--fw-strong);
  letter-spacing: -0.018em;
  color: var(--fg);
  white-space: nowrap;
}
.mh-meta {
  font-size: var(--fs-meta);
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* —— 组件内部分区导航：与组件名之间一条发丝竖线分隔，
       让"我是谁"和"我能去哪"读成两件事 —— */
.mh-nav {
  display: flex;
  align-items: center;
  gap: 2px;
  min-width: 0;
  padding-left: 14px;
  border-left: 1px solid var(--c-rule);
  height: 22px;
}
.mh-nav-item {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 11px;
  border: none;
  background: none;
  border-radius: 7px;
  font-size: var(--fs-body);
  letter-spacing: var(--ls-body);
  color: var(--fg-2);
  text-decoration: none;
  white-space: nowrap;
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
.mh-nav-item:hover {
  color: var(--fg);
  background: var(--hover, rgba(255, 255, 255, 0.055));
}
.mh-nav-item.on {
  color: var(--fg);
  font-weight: var(--fw-em);
  background: var(--hover, rgba(255, 255, 255, 0.055));
}
/* 选中下划线贴在文字下方，比"整块高亮"轻，与全站的 tab 语言一致 */
.mh-nav-item.on::after {
  content: "";
  position: absolute;
  left: 11px;
  right: 11px;
  bottom: 3px;
  height: 1.5px;
  border-radius: 2px;
  background: var(--c-accent);
}
.mh-nav-item.off {
  /* 置灰项用 --c-fg-2 + opacity .75：既弱于可点项（--c-fg），又保底可读。
     用户得先看清这个词才知道这块功能叫什么，再去 hover 读 why。 */
  color: var(--fg-2);
  opacity: 0.75;
  cursor: not-allowed;
}
.mh-nav-item.off:hover {
  background: none;
}
.mh-nav-n {
  font-size: 10px;
  line-height: 1;
  padding: 2px 5px;
  border-radius: 4px;
  color: var(--fg-2);
  background: var(--hover, rgba(255, 255, 255, 0.07));
  font-variant-numeric: tabular-nums;
}
.mh-nav-item.on .mh-nav-n {
  color: var(--c-accent-bright, var(--c-accent));
  background: color-mix(in srgb, var(--c-accent) 14%, transparent);
}

.mh-sp {
  flex: 1;
}

/* —— 搜索：栏里唯一的独立控件（玻璃药丸） —— */
.mh-search {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 30px;
  padding: 0 14px 0 11px;
  border-radius: var(--r-pill);
  border: 1px solid var(--c-rule);
  background: var(--hover, rgba(255, 255, 255, 0.05));
  color: var(--fg-2);
  cursor: pointer;
  flex-shrink: 0;
  transition: color var(--dur-2) var(--ease-out), border-color var(--dur-2) var(--ease-out);
}
.mh-search-txt {
  color: inherit;
}
.mh-search:hover {
  color: var(--fg);
  border-color: color-mix(in srgb, var(--c-accent) 40%, transparent);
}
/* 键帽：把「⌘K」写在控件上，快捷键才有人知道（以前只写在 title 里） */
.mh-search-kbd {
  padding: 1px 5px;
  border-radius: 5px;
  box-shadow: inset 0 0 0 1px var(--c-rule);
  font-family: var(--font-mono);
  font-size: 10px;
  line-height: 1.5;
  color: var(--fg-3, var(--fg-2));
}

/* —— 图标按钮（主题入口）—— 与搜索药丸同高，图标居中 —— */
.mh-icon-btn {
  display: inline-grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: none;
  color: var(--fg-2);
  cursor: pointer;
  flex-shrink: 0;
  transition: color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
.mh-icon-btn:hover {
  color: var(--fg);
  background: var(--hover, rgba(255, 255, 255, 0.055));
}

/* —— 用户 —— */
.mh-user {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  padding: 0;
  border: none;
  background: linear-gradient(140deg, #b98a45, #6d4a2a);
  color: #fff;
  cursor: pointer;
  flex-shrink: 0;
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.3),
    0 2px 8px rgba(0, 0, 0, 0.35);
}
.mh-user svg {
  opacity: 0.92;
}

/* 窄窗：分区导航横向滚动而不是换行（换行会把顶栏撑成两行，吸顶高度不稳定） */
@media (max-width: 1180px) {
  .mh {
    padding: 8px var(--sp-5) 0;
  }
  .mh-inner {
    gap: 10px;
  }
  .mh-meta {
    display: none;
  }
  .mh-nav {
    padding-left: 10px;
    overflow-x: auto;
    scrollbar-width: none;
  }
  .mh-nav::-webkit-scrollbar {
    display: none;
  }
}
@media (max-width: 860px) {
  .mh-title {
    font-size: var(--fs-title);
  }
  .mh-search-txt {
    display: none;
  }
  .mh-search-kbd {
    display: none;
  }
  .mh-search {
    padding: 0 10px;
  }
  .mh-nav-item {
    padding: 0 7px;
  }
}
</style>
