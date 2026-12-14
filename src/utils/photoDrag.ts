/**
 * 托盘素材拖拽的跨组件约定（FEAT-275 · 拼图/加边框「把素材拖到画布上」）
 * ===================================================================
 * 托盘缩略图（PhotoTray）→ 画布元素（FrameCanvas）之间只传一个下标：
 * 用**自定义 MIME** 而不是 `text/plain`，避免和「从系统拖进来的图片文件」
 * （那类走 `Files`）混在一起 —— 我们只处理自己发的这一种。
 */

/** 自定义拖拽类型：值为「托盘里的第几张」 */
export const PHOTO_DRAG_MIME = "application/x-lumaparch-photo";

/** 拖起某张素材时写入 dataTransfer */
export function setDraggedPhoto(e: DragEvent, index: number): void {
  const dt = e.dataTransfer;
  if (!dt) return;
  dt.setData(PHOTO_DRAG_MIME, String(index));
  dt.effectAllowed = "copy";
}

/** dragover 阶段判断：这次拖的是不是我们自己的素材（此时还读不到值，只能看 types） */
export function isDraggingPhoto(e: DragEvent): boolean {
  const dt = e.dataTransfer;
  if (!dt) return false;
  return Array.from(dt.types ?? []).includes(PHOTO_DRAG_MIME);
}

/** drop 阶段读出下标；不是我们的素材或值非法时返回 null */
export function readDraggedPhoto(e: DragEvent): number | null {
  const raw = e.dataTransfer?.getData(PHOTO_DRAG_MIME);
  if (raw == null || raw === "") return null;
  const n = Number(raw);
  return Number.isInteger(n) && n >= 0 ? n : null;
}

/**
 * 第二种拖拽约定（FEAT-276 · 工作台「把底部胶片条照片拖到拼图格子」）
 * ===================================================================
 * 托盘（PhotoTray）那边传的是「下标」，但工作台胶片条里的照片来自工作集，
 * 未必都在托盘里，下标对不上号。所以这里单独用一个 **路径** MIME：
 * 拖的是一张照片的绝对路径，落点时父层再把它映射到「拼图素材表」的下标。
 * 与下标 MIME 分开，互不干扰。
 */

/** 自定义拖拽类型：值为「照片的绝对路径」 */
export const PHOTO_PATH_MIME = "application/x-lumaparch-photo-path";

/** 拖起某张照片时写入 dataTransfer（路径口径） */
export function setDraggedPhotoPath(e: DragEvent, path: string): void {
  const dt = e.dataTransfer;
  if (!dt) return;
  dt.setData(PHOTO_PATH_MIME, path);
  dt.effectAllowed = "copy";
}

/** dragover 阶段判断：这次拖的是不是「路径口径」的照片 */
export function isDraggingPhotoPath(e: DragEvent): boolean {
  const dt = e.dataTransfer;
  if (!dt) return false;
  return Array.from(dt.types ?? []).includes(PHOTO_PATH_MIME);
}

/** drop 阶段读出路径；不是我们的照片时返回空串 */
export function readDraggedPhotoPath(e: DragEvent): string {
  return e.dataTransfer?.getData(PHOTO_PATH_MIME) ?? "";
}
