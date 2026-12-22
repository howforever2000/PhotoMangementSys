/**
 * 景深虚化 · 对焦框（模拟相机 AF 框）几何与深度采样（纯函数）
 * ===================================================================
 * 景深虚化不再给「相对对焦距离」滑条：对焦位置由画面上的绿色对焦框决定。
 * 用户在预览图上拖动对焦框 → 取框中心处的相对深度 → 换算回算子参数 `focus`。
 *
 * 两边的口径（与后端 `depth_effects.bokeh` 一致）：
 *   - 深度网格 near ∈ [0,1]，1 = 最近、0 = 最远（`ai_depth_map` 返回 0..1000 量化值）；
 *   - 参数 `focus` ∈ [0,100]，0 = 对在最近处、100 = 对在最远处
 *     （后端 `focus = 1 - focus/100` 得到归一化对焦深度 1→0，即从最近到最远）。
 *
 * 为什么对焦框位置要从 `focus` 反推：参数才是唯一真相源 —— 它会被记忆、复位、
 * 随链条一起提交给后端；位置若另存一份，迟早出现「框在这、虚化在那」。
 */

/** 深度网格：`near` 行优先、0..1000 量化（近 1000 / 远 0），与 /ai_depth_map 一致 */
export interface DepthGrid {
  width: number;
  height: number;
  near: number[];
}

/** 归一化坐标（相对图片宽/高，0..1） */
export interface Point {
  x: number;
  y: number;
}

/** 像素矩形（相对某个容器左上角） */
export interface PixelRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

function clamp01(v: number): number {
  return v < 0 ? 0 : v > 1 ? 1 : v;
}

/**
 * 图片以 `object-fit: contain` 画在 `w × h` 容器里时，图片本体的矩形。
 * 对焦框必须只落在图片内（四周黑边不算），所以按这个矩形摆。
 */
export function containRect(w: number, h: number, aspect: number): PixelRect {
  if (!(w > 0) || !(h > 0)) return { left: 0, top: 0, width: 0, height: 0 };
  const ar = aspect > 0 ? aspect : 1;
  let rw = w;
  let rh = h;
  if (w / h > ar) {
    // 容器比图片更宽：高度顶满，左右留黑
    rh = h;
    rw = h * ar;
  } else {
    // 容器比图片更高：宽度顶满，上下留黑
    rw = w;
    rh = w / ar;
  }
  return { left: (w - rw) / 2, top: (h - rh) / 2, width: rw, height: rh };
}

/** 网格是否可用（尺寸合法、数据长度对得上） */
export function gridUsable(grid: DepthGrid | null | undefined): grid is DepthGrid {
  return (
    !!grid &&
    grid.width > 1 &&
    grid.height > 1 &&
    Array.isArray(grid.near) &&
    grid.near.length === grid.width * grid.height
  );
}

/**
 * 双线性采样归一化深度（0..1，1 = 最近）。坐标越界按边界夹取。
 *
 * 网格是 `cv2.resize(..., INTER_AREA)` 缩出来的：每个格子的值代表**该格中心**的深度
 * （不是网格角点），所以先按「格中心 = (i+0.5)/w」对齐再插值 —— 这样在格子中心采样
 * 拿到的就是该格的原始值，和 `nearestPoint` 的取点口径逐格自洽。
 */
export function nearAt(grid: DepthGrid, p: Point): number {
  const w = grid.width;
  const h = grid.height;
  const gx = Math.max(0, Math.min(w - 1, clamp01(p.x) * w - 0.5));
  const gy = Math.max(0, Math.min(h - 1, clamp01(p.y) * h - 0.5));
  const x0 = Math.floor(gx);
  const y0 = Math.floor(gy);
  const x1 = Math.min(w - 1, x0 + 1);
  const y1 = Math.min(h - 1, y0 + 1);
  const fx = gx - x0;
  const fy = gy - y0;
  const at = (x: number, y: number): number => (grid.near[y * w + x] ?? 0) / 1000;
  const top = at(x0, y0) * (1 - fx) + at(x1, y0) * fx;
  const bottom = at(x0, y1) * (1 - fx) + at(x1, y1) * fx;
  return clamp01(top * (1 - fy) + bottom * fy);
}

/** 采样深度（near 0..1）→ 算子参数 `focus`（0..100 整数，四舍五入） */
export function focusFromNear(near01: number): number {
  return Math.round(clamp01(1 - near01) * 100);
}

/**
 * 给定 `focus` 参数，在深度网格里找「深度最接近该对焦距离」的位置（单元格中心）。
 *
 * 多个格子的深度同样接近（深度图是大面积连续量，常见）时，优先靠近 `prefer`
 * （当前框的位置，缺省画面中心）—— 这样外部改参数/换图后框只会在附近微调，
 * 不会突然跳到画面另一头。
 */
export function nearestPoint(grid: DepthGrid, focus: number, prefer?: Point): Point {
  const w = grid.width;
  const h = grid.height;
  const target = 1 - clamp01(focus / 100);
  const ref = prefer ?? { x: 0.5, y: 0.5 };

  let minDelta = Infinity;
  for (let i = 0; i < w * h; i++) {
    const d = Math.abs((grid.near[i] ?? 0) / 1000 - target);
    if (d < minDelta) minDelta = d;
  }

  // 容差 1%（量化步长 0.001 之上的一档）：避免因浮点/取整差异只剩唯一一个格子
  const tol = minDelta + 0.01;
  let best: Point = { x: 0.5, y: 0.5 };
  let bestDist = Infinity;
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const near = (grid.near[y * w + x] ?? 0) / 1000;
      if (Math.abs(near - target) > tol) continue;
      const px = (x + 0.5) / w;
      const py = (y + 0.5) / h;
      const dist = (px - ref.x) ** 2 + (py - ref.y) ** 2;
      if (dist < bestDist) {
        bestDist = dist;
        best = { x: px, y: py };
      }
    }
  }
  return best;
}
