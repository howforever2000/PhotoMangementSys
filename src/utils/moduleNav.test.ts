import { test } from "node:test";
import assert from "node:assert/strict";

import {
  isModuleNavTargetActive,
  scanSidebarGroups,
  smartSidebarGroups,
} from "./moduleNav.ts";

test("智慧相册侧栏覆盖原七个分区且分组顺序稳定", () => {
  const groups = smartSidebarGroups(25);
  assert.deepEqual(groups.map((g) => g.label), ["探索照片", "回忆与检索"]);
  assert.deepEqual(
    groups.flatMap((g) => g.items.map((i) => i.label)),
    ["全局概览", "内容分类", "人物", "地点", "回忆", "时间线", "智能搜索"],
  );
  assert.equal(groups[0].items[2].count, 25);
  assert.equal(smartSidebarGroups()[0].items[2].count, undefined);
});

test("扫描侧栏直接覆盖五个既有分区", () => {
  const groups = scanSidebarGroups();
  assert.deepEqual(
    groups.flatMap((g) => g.items.map((i) => i.label)),
    ["全局扫描", "重复清理", "废片清理", "入库体检", "扫描分组工具"],
  );
});

test("路径与 tab 双重判定：默认 tab、人物附属参数、子路由均不串高亮", () => {
  assert.equal(isModuleNavTargetActive("/smart?tab=overview", "/smart", undefined, "overview"), true);
  assert.equal(isModuleNavTargetActive("/smart?tab=face", "/smart", "face", "overview"), true);
  assert.equal(
    isModuleNavTargetActive("/smart?tab=face", "/smart", "face", "overview"),
    true,
  );
  assert.equal(isModuleNavTargetActive("/smart?tab=category", "/smart", "face", "overview"), false);
  assert.equal(isModuleNavTargetActive("/memories", "/memories", undefined, "overview"), true);
  assert.equal(isModuleNavTargetActive("/smart?tab=overview", "/memories", undefined, "overview"), false);
  assert.equal(isModuleNavTargetActive("/memories", "/memories", "overview", "overview"), false);
  assert.equal(isModuleNavTargetActive("/memories", "/timeline", undefined, "overview"), false);
  assert.equal(isModuleNavTargetActive("/scan?tab=global", "/scan/test", undefined), false);
  assert.equal(isModuleNavTargetActive("/scan/test", "/scan/test", undefined), true);
  assert.equal(isModuleNavTargetActive("/scan?tab=dedupe", "/scan", "dedupe"), true);
});
