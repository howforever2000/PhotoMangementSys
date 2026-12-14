/**
 * 拼图格子投放层几何（FEAT-276）
 * ===================================================================
 * 把「拼图」的每个格子换算成**成品画布**上的归一化矩形，供工作台的透明投放层
 * （`WorkbenchCollageDrop`）叠加在成品图上 —— 用户把照片拖到某一格就替换那一格。
 *
 * 两种成品画布：
 *  - 纯拼图链：成品画布 = 拼图版式本身，格子元素矩形直接就是投放区。
 *  - 「拼图 + 外面再套加边框」：成品画布 = 边框版式。后端 `render_on` 把整幅拼图
 *    按图片元素的 `fit`（cover / contain，缺省 contain）放进边框的某个「图片窗口」，
 *    所以要把每个拼图格子先按 fit 摆进窗口、再换算进边框画布坐标。
 *
 * 纯函数，便于单测；坐标口径与 `FrameDoc` 一致（x/y/w/h 均为相对画布宽/高的比例）。
 */
import { aspectOf, type FrameDoc } from "./frameLayout.ts";

export interface DropCell {
  /** 该格在拼图 `doc.elements` 里的下标（落格时按它定位元素） */
  index: number;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface CollageDropGeometry {
  cells: DropCell[];
  /** 成品画布的宽高比（width / height），用来在成品图上复刻 contain 留白 */
  aspect: number;
}

/**
 * @param collageDoc 拼图版式文档
 * @param frameDoc   外层「加边框」版式文档；null = 纯拼图（没有边框包裹）
 * @param photoAspect 当前照片宽高比（版式 ratio='photo' 时用它算画布比）
 */
export function collageDropGeometry(
  collageDoc: FrameDoc,
  frameDoc: FrameDoc | null | undefined,
  photoAspect: number,
): CollageDropGeometry {
  const ca = aspectOf(collageDoc.ratio, photoAspect);
  const indexed = collageDoc.elements
    .map((el, index) => ({ el, index }))
    .filter(({ el }) => el.type === "photo");

  // 纯拼图：格子矩形即投放区
  if (!frameDoc) {
    return {
      cells: indexed.map(({ el, index }) => ({ index, x: el.x, y: el.y, w: el.w, h: el.h })),
      aspect: ca,
    };
  }

  // 边框套拼图
  const fa = aspectOf(frameDoc.ratio, ca);
  const photoEls = frameDoc.elements.filter((el) => el.type === "photo");
  // 取面积最大的图片元素当「拼图窗口」（普通边框版式通常只有一个图片元素）
  const win =
    [...photoEls].sort((a, b) => b.w * b.h - a.w * a.h)[0] ??
    { x: 0.08, y: 0.08, w: 0.84, h: 0.84, fit: "contain" as const };
  const fit = win.fit === "cover" ? "cover" : "contain";

  // 在「画布宽 = fa、高 = 1」的像素空间里算：拼图名义尺寸 (ca × 1) 按 fit 塞进窗口
  const wx = win.x * fa;
  const wy = win.y;
  const ww = win.w * fa;
  const wh = win.h;
  const s = fit === "cover" ? Math.max(ww / ca, wh) : Math.min(ww / ca, wh);
  const dispW = ca * s;
  const dispH = s;
  const ox = (ww - dispW) / 2;
  const oy = (wh - dispH) / 2;

  const cells = indexed.map(({ el, index }) => ({
    index,
    // 拼图格 → 窗口像素 → 归一化回整幅成品画布
    x: (wx + ox + el.x * dispW) / fa,
    y: wy + oy + el.y * dispH,
    w: (el.w * dispW) / fa,
    h: el.h * dispH,
  }));
  return { cells, aspect: fa };
}
