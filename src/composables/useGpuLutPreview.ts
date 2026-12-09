/**
 * 把「后端烘焙的基线图 + 3D LUT」渲染到一块 canvas 上（GPU 即时调色）。
 * ===================================================================
 * 与 `useWorkbenchPreview` 的 `lut` ref 对接：当预览结果可 LUT 化时，
 * 页面把 `<canvas ref>` 交给本组合式，即可用 WebGL2 施加调色；
 * 拖动强度滑杆只改 uniform（`strength`），不再回后端。
 *
 * 无 WebGL2 / 无 lut 载荷时 `gpuActive=false`，调用方应回退显示后端 data URL 的 `<img>`。
 */
import { onUnmounted, ref, watch, type Ref } from "vue";
import { GpuLutRenderer, isWebgl2Available, parseLutPayload } from "../utils/gpuLutPreview";

export interface LutPayload {
  /** 基线图 data URL（后端返回的「未施加点运算」图） */
  baseImage: string;
  /** 33³ LUT 的 base64（RGB，C 序 r 最快） */
  lutBase64: string;
  lutSize: number;
}

export function useGpuLutPreview(
  canvas: Ref<HTMLCanvasElement | null>,
  payload: Ref<LutPayload | null>,
) {
  const supported = isWebgl2Available();
  const strength = ref(1);
  const gpuActive = ref(false);
  const error = ref("");

  let renderer: GpuLutRenderer | null = null;
  /** 当前已上传的基线图 data URL，避免同图重复解码上传 */
  let baseLoaded = "";

  async function apply(): Promise<void> {
    const p = payload.value;
    if (!supported || !p || !canvas.value) {
      gpuActive.value = false;
      return;
    }
    try {
      if (!renderer) renderer = new GpuLutRenderer(canvas.value);
      if (baseLoaded !== p.baseImage) {
        await renderer.setBaseImage(p.baseImage);
        baseLoaded = p.baseImage;
      }
      renderer.setLut(parseLutPayload(p.lutBase64, p.lutSize));
      renderer.setStrength(strength.value);
      renderer.render();
      gpuActive.value = true;
      error.value = "";
    } catch (e) {
      error.value = String(e);
      gpuActive.value = false;
    }
  }

  // lut 载荷变化（换图 / 换配方 / 重算）→ 重新上传并渲染
  watch(payload, () => void apply());
  // 强度滑杆 → 只重画，不请求
  watch(strength, (s) => {
    if (renderer && gpuActive.value) {
      renderer.setStrength(s);
      renderer.render();
    }
  });

  onUnmounted(() => {
    renderer?.dispose();
    renderer = null;
  });

  return { supported, strength, gpuActive, error, apply };
}
