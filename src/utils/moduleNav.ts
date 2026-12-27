import { SCAN_SECTIONS, SCAN_TOOL_TAB } from "./scanModuleTabs.ts";

export interface ModuleNavItem {
  key: string;
  label: string;
  icon: string;
  /** 内部路由目标；状态型分区显式携带 ?tab=，保证刷新与高亮稳定 */
  to: string;
  count?: number;
}

export interface ModuleNavGroup {
  label: string;
  items: ModuleNavItem[];
}

/** 智慧相册跨路由统一侧栏：4 个页内 tab + 3 个既有子路由，一个不少 */
export function smartSidebarGroups(personCount?: number): ModuleNavGroup[] {
  return [
    {
      label: "探索照片",
      items: [
        { key: "overview", label: "全局概览", icon: "overview", to: "/smart?tab=overview" },
        { key: "category", label: "内容分类", icon: "category", to: "/smart?tab=category" },
        {
          key: "face",
          label: "人物",
          icon: "face",
          to: "/smart?tab=face",
          ...(personCount ? { count: personCount } : {}),
        },
        { key: "location", label: "地点", icon: "location", to: "/smart?tab=location" },
      ],
    },
    {
      label: "回忆与检索",
      items: [
        { key: "memories", label: "回忆", icon: "memories", to: "/memories" },
        { key: "timeline", label: "时间线", icon: "timeline", to: "/timeline" },
        { key: "search", label: "智能搜索", icon: "search", to: "/search" },
      ],
    },
  ];
}

/** 图片扫描跨子页统一侧栏：直接派生自 SCAN_SECTIONS 单一真值 */
export function scanSidebarGroups(): ModuleNavGroup[] {
  const icons: Record<string, string> = {
    global: "scan",
    dedupe: "dedupe",
    junk: "junk",
    health: "health",
  };
  return [
    {
      label: "扫描中心",
      items: SCAN_SECTIONS.map((s) => ({
        key: s.key,
        label: s.navLabel,
        icon: icons[s.key] ?? "scan",
        to: `/scan?tab=${s.key}`,
      })),
    },
    {
      label: "整理工具",
      items: [
        {
          key: "tool",
          label: SCAN_TOOL_TAB.label,
          icon: "tool",
          to: SCAN_TOOL_TAB.to ?? "/scan/test",
        },
      ],
    },
  ];
}

function targetQueryTab(query: string): string | null {
  return new URLSearchParams(query).get("tab");
}

/**
 * 侧栏项激活判定（纯函数）：
 * - 路径必须相同（不做前缀模糊匹配，避免 /scan 与 /scan/test 同时高亮）；
 * - 路径带 tab 语义时只比较 tab，忽略 person 等附属 query；
 * - 未带 tab 的路由项只在当前路径也不带 tab 语义时高亮。
 */
export function isModuleNavTargetActive(
  targetTo: string,
  currentPath: string,
  currentTab?: unknown,
  defaultTab = "",
): boolean {
  const parsed = new URL(targetTo, "http://lumaperch.local");
  if (parsed.pathname !== currentPath) return false;

  const targetTab = targetQueryTab(parsed.search);
  const rawCurrent = typeof currentTab === "string" ? currentTab : "";
  if (targetTab !== null) return (rawCurrent || defaultTab) === targetTab;
  // 无 tab 的普通子路由（/memories 等）只在自身当前页高亮，不能继承模块默认 tab
  return rawCurrent === "";
}
