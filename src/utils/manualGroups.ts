/**
 * 手动排序：左栏「分类」大组（FEAT-229）
 *
 * 左栏只列**一级大组**（parent_id === null），点一下跳转到右侧手动树里的那一组；
 * 计数 = 本组 + 全部子组里的相册数（用户心里的「这个大组里有多少册」）。
 *
 * 分组树由 ManualSort 加载后 emit 给 AlbumList（同一份数据），所以这里只做纯计算，
 * 不重复调 `get_manual_tree`，也不会出现两边数据不一致。
 */
import type { Folder, ManualTree } from "../types/folder";

export interface ManualGroupBucket {
  id: number;
  name: string;
  count: number;
}

/** 一级大组，按 sort_order 排序（与右侧手动树同序） */
export function topLevelGroups(tree: ManualTree | null | undefined): ManualGroupBucket[] {
  if (!tree) return [];

  const children = new Map<number, Folder[]>();
  for (const f of tree.folders) {
    if (f.parent_id == null) continue;
    const list = children.get(f.parent_id) ?? [];
    list.push(f);
    children.set(f.parent_id, list);
  }

  const ownCount = new Map<number, number>();
  for (const entry of tree.folder_albums) {
    ownCount.set(entry.folder_id, entry.album_ids.length);
  }

  /* 树最多三级、由后端保证无环；递归只在内存里做，成本可忽略。 */
  const total = (id: number): number =>
    (ownCount.get(id) ?? 0) +
    (children.get(id) ?? []).reduce((n, child) => n + total(child.id), 0);

  return tree.folders
    .filter((f) => f.parent_id == null)
    .sort((a, b) => a.sort_order - b.sort_order)
    .map((f) => ({ id: f.id, name: f.name, count: total(f.id) }));
}

/** 「未分组」大组的相册数（不属于任何分组、停在最顶层的那些） */
export function rootAlbumCount(tree: ManualTree | null | undefined): number {
  return tree?.root_albums.length ?? 0;
}
