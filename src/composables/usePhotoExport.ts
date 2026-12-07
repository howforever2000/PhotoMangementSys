/**
 * 照片批量导出（FEAT-239）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 两个出口，一份编排
 * ──────────────────────────────────────────────────────────────────────────
 * 用户要的是「把选中的照片弄出去」，具体有两种做法：
 *   ① **复制地址** —— 路径清单进剪贴板，粘到任何地方（资源管理器地址栏、
 *      脚本、别的工具）。不占磁盘，不动原文件。
 *   ② **复制到指定文件夹** —— 把**原图文件**复制到目标目录（像 PhotoGrid 的
 *      「导出选中…」）。这一步复用后端 `export_photos` 命令，它已经处理了
 *      重名去重（file.jpg → file_1.jpg）、同名跳过、以及可选的「导出清单.txt」。
 *
 * 为什么不自己写复制逻辑：后端 `photos.rs::export_photos` 已经在做这件事，
 * 且它跑在 Rust 侧（错误处理与日志齐全）。前端再写一遍 fs copy 会分裂。
 *
 * 为什么不引入 tauri-plugin-fs 写清单文件：项目明确不引入新依赖
 * （见 `TestScan.vue` 头注释 C4）。「复制地址」走剪贴板即可落地。
 */
import { ref } from "vue";
import { open } from "@tauri-apps/plugin-dialog";
import { useAlbumStore } from "../stores/album";
import { useNotify } from "./useNotify";
import { copyTextToClipboard, pathsToText } from "../utils/clipboard";

export function usePhotoExport() {
  const albumStore = useAlbumStore();
  const notify = useNotify();

  /** 导出中（防重复点击） */
  const busy = ref(false);

  /**
   * 复制选中照片的地址清单到剪贴板
   *
   * @param paths 选中的照片路径
   * @returns 是否成功（调用方据此决定要不要再弹提示）
   */
  async function copyPaths(paths: readonly string[]): Promise<boolean> {
    const list = [...new Set(paths)].filter(Boolean);
    if (!list.length) {
      notify.warning("没有可复制的照片", "请先勾选至少一张");
      return false;
    }
    const ok = await copyTextToClipboard(pathsToText(list));
    if (ok) {
      notify.success(
        `已复制 ${list.length} 条地址`,
        "粘贴到资源管理器地址栏或任意文本文件即可",
      );
    } else {
      notify.error(
        "复制失败",
        "剪贴板不可用，请确认窗口处于前台后重试（也可手动复制路径）",
      );
    }
    return ok;
  }

  /**
   * 把选中照片的**原图**复制到用户指定目录
   *
   * 复用后端 `export_photos`：重名自动加序号、目标已存在则跳过（不覆盖）、
   * 并在目标目录生成「导出清单.txt」记录原图路径。
   */
  async function exportToFolder(paths: readonly string[]): Promise<boolean> {
    const list = [...new Set(paths)].filter(Boolean);
    if (!list.length) {
      notify.warning("没有可导出的照片", "请先勾选至少一张");
      return false;
    }
    if (busy.value) return false;
    let dir: string | null = null;
    try {
      dir = await open({ directory: true, title: "选择导出目录" });
    } catch (e) {
      notify.error("选择目录失败", String(e));
      return false;
    }
    // 用户取消
    if (!dir || typeof dir !== "string") return false;
    busy.value = true;
    try {
      const outcome = await albumStore.exportPhotos(list, dir, true);
      notify.success(
        "导出完成",
        `已导出 ${outcome.copied} 张到 ${dir}` +
          (outcome.skipped ? `（跳过已存在 ${outcome.skipped} 张）` : "") +
          (outcome.failed
            ? `（${outcome.failed} 张失败：${outcome.failed_paths.slice(0, 3).join("、")}）`
            : ""),
      );
      return outcome.failed === 0;
    } catch (e) {
      notify.error("导出失败", String(e));
      return false;
    } finally {
      busy.value = false;
    }
  }

  return { busy, copyPaths, exportToFolder };
}
