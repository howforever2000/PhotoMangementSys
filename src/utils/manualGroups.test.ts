/**
 * 手动排序左栏「分类」大组计数（FEAT-229）
 *
 * 运行：node --experimental-strip-types --test src/utils/manualGroups.test.ts
 */
import test from "node:test";
import assert from "node:assert/strict";
import type { ManualTree } from "../types/folder.ts";
import { rootAlbumCount, topLevelGroups } from "./manualGroups.ts";

function tree(): ManualTree {
  return {
    folders: [
      { id: 1, name: "旅行", parent_id: null, level: 1, sort_order: 2, description: null, tags: [] },
      { id: 2, name: "家人", parent_id: null, level: 1, sort_order: 1, description: null, tags: [] },
      { id: 3, name: "川西", parent_id: 1, level: 2, sort_order: 1, description: null, tags: [] },
      { id: 4, name: "2026", parent_id: 3, level: 3, sort_order: 1, description: null, tags: [] },
    ],
    folder_albums: [
      { folder_id: 1, album_ids: [10] },
      { folder_id: 3, album_ids: [11, 12] },
      { folder_id: 4, album_ids: [13] },
      { folder_id: 2, album_ids: [] },
    ],
    root_albums: [
      { album_id: 20, sort_order: 1 },
      { album_id: 21, sort_order: 2 },
    ],
  };
}

test("一级大组按 sort_order 排序", () => {
  assert.deepEqual(
    topLevelGroups(tree()).map((g) => g.name),
    ["家人", "旅行"],
  );
});

test("大组计数包含全部子组（三级也计入）", () => {
  const groups = topLevelGroups(tree());
  assert.equal(groups.find((g) => g.id === 1)?.count, 4); // 10 + 11 + 12 + 13
  assert.equal(groups.find((g) => g.id === 2)?.count, 0);
});

test("未分组计数只数停在最顶层的相册", () => {
  assert.equal(rootAlbumCount(tree()), 2);
});

test("空树 / 未加载不加戏", () => {
  assert.deepEqual(topLevelGroups(null), []);
  assert.equal(rootAlbumCount(undefined), 0);
});
