/**
 * GPU 3D-LUT 预览渲染器（WebGL2）
 * ===================================================================
 * 背景：工坊「调色 / 滤镜」预览慢，瓶颈是 CPU 逐像素跑 numpy —— 尤其 `apply_cube` 每次
 * 都要把 33³ 的运行时 LUT 稠密化成 97³ 常量表（单张建表 0.6~0.9s）再做 gather。
 *
 * 做法：后端 `lutexport.build_point_lut` 把**纯点运算链**（auto_grade / local_vibrance）
 * 烘焙成一张 33³ LUT + 一张「未施加点运算的基线图」；这里在 GPU 上对基线图做一次
 * 三线性 3D 纹理采样即可施加调色 —— 硬件每像素几次纹理取样，无稠密表、无 numpy。
 * 拖强度滑杆只改一个 uniform，不再回后端。
 *
 * 边界（与后端 `lut_eligible` 对齐）：
 *   - 只覆盖**逐像素点运算**（auto_grade / local_vibrance，见 `lut_eligible`）。
 *   - 邻域（清晰度）、人脸/磨皮/超分、film 颗粒不是点函数 → 后端 `lutEligible=false`，
 *     本渲染器不接管，调用方继续用后端 data URL 路径。
 *
 * 保真度：后端基准脚本 `bench/verify_gpu_lut.py` 实测，本模块用的三线性采样与后端
 * `execute_plan` 输出 PSNR 48.3~48.7dB；`apply_cube` 逐字节路径 54~58dB。
 *
 * 注意：本文件是纯前端 WebGL2，**只能在真实 webview 里验证帧率**；`applyLutCpu` 提供
 * 与着色器同式的 CPU 参考实现，供无 WebGL 环境回退与数值对照。
 */

/** LUT 立方体边长与扁平数据（C 序，r 最快；与后端 `build_point_lut` 一致）。 */
export interface LutData {
  n: number;
  bytes: Uint8Array;
}

/** base64 → 字节（LUT 走 JSON 过桥时是 base64）。 */
export function b64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

/** 解析后端返回的 `{lut: base64, lutSize: n}`。尺寸与字节数不符时抛错（不静默出黑图）。 */
export function parseLutPayload(lutB64: string, n: number): LutData {
  const bytes = b64ToBytes(lutB64);
  const expect = n * n * n * 3;
  if (bytes.length !== expect) {
    throw new Error(`LUT 字节数 ${bytes.length} ≠ ${n}³×3=${expect}`);
  }
  return { n, bytes };
}

/**
 * 与着色器同式的 CPU 三线性查表（RGBA 输入输出）。
 * 用作无 WebGL 时的回退、以及回归测试的数值基准。
 */
export function applyLutCpu(
  lut: LutData,
  rgba: Uint8ClampedArray,
  width: number,
  height: number,
  strength: number,
): Uint8ClampedArray {
  const { n, bytes } = lut;
  const out = new Uint8ClampedArray(rgba.length);
  const at = (r: number, g: number, b: number, ch: number): number =>
    bytes[((b * n + g) * n + r) * 3 + ch];
  // 三线性插值（与着色器同式）
  const lerp = (a: number, b: number, t: number): number => a + (b - a) * t;
  const s = Math.max(0, Math.min(1, strength));
  for (let p = 0; p < width * height; p++) {
    const o = p * 4;
    const r = rgba[o];
    const g = rgba[o + 1];
    const b = rgba[o + 2];
    const xr = (r / 255) * (n - 1);
    const xg = (g / 255) * (n - 1);
    const xb = (b / 255) * (n - 1);
    const r0 = Math.min(n - 1, Math.floor(xr));
    const g0 = Math.min(n - 1, Math.floor(xg));
    const b0 = Math.min(n - 1, Math.floor(xb));
    const r1 = Math.min(n - 1, r0 + 1);
    const g1 = Math.min(n - 1, g0 + 1);
    const b1 = Math.min(n - 1, b0 + 1);
    const fr = xr - r0;
    const fg = xg - g0;
    const fb = xb - b0;
    for (let ch = 0; ch < 3; ch++) {
      const c00 = lerp(at(r0, g0, b0, ch), at(r1, g0, b0, ch), fr);
      const c10 = lerp(at(r0, g1, b0, ch), at(r1, g1, b0, ch), fr);
      const c01 = lerp(at(r0, g0, b1, ch), at(r1, g0, b1, ch), fr);
      const c11 = lerp(at(r0, g1, b1, ch), at(r1, g1, b1, ch), fr);
      const c0 = lerp(c00, c10, fg);
      const c1 = lerp(c01, c11, fg);
      const v = lerp(c0, c1, fb);
      const src = ch === 0 ? r : ch === 1 ? g : b;
      out[o + ch] = Math.round(src + (v - src) * s);
    }
    out[o + 3] = 255;
  }
  return out;
}

const VERT = `#version 300 es
in vec2 aPos;
out vec2 vUv;
void main() {
  vUv = aPos * 0.5 + 0.5;
  gl_Position = vec4(aPos, 0.0, 1.0);
}`;

const FRAG = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uBase;
uniform sampler3D uLut;
uniform float uN;        // LUT 边长
uniform float uStrength; // 0..1 与基线混合
out vec4 outColor;
void main() {
  vec4 base = texture(uBase, vUv);
  // 三线性：把 [0,1] 颜色映射到纹理节点中心（节点数 N，两端各半格）
  vec3 c = clamp(base.rgb, 0.0, 1.0);
  vec3 uvw = (c * (uN - 1.0) + 0.5) / uN;
  vec3 graded = texture(uLut, uvw).rgb;
  outColor = vec4(mix(base.rgb, graded, uStrength), base.a);
}`;

/** 是否具备 WebGL2（不支持时调用方应回退到后端 data URL 路径）。 */
export function isWebgl2Available(): boolean {
  try {
    const c = document.createElement("canvas");
    return !!c.getContext("webgl2");
  } catch {
    return false;
  }
}

function compile(gl: WebGL2RenderingContext, type: number, src: string): WebGLShader {
  const sh = gl.createShader(type)!;
  gl.shaderSource(sh, src);
  gl.compileShader(sh);
  if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
    const log = gl.getShaderInfoLog(sh);
    gl.deleteShader(sh);
    throw new Error(`shader 编译失败: ${log}`);
  }
  return sh;
}

/**
 * 一个 canvas 上的 3D-LUT 预览渲染器。
 * 用法：new GpuLutRenderer(canvas) → setBaseImage(src) → setLut(parseLutPayload(...)) → render()。
 * 拖强度：setStrength(s); render()（无需回后端）。
 */
export class GpuLutRenderer {
  private gl: WebGL2RenderingContext;
  private prog: WebGLProgram;
  private baseTex: WebGLTexture;
  private lutTex: WebGLTexture;
  private uBase: WebGLUniformLocation | null;
  private uLut: WebGLUniformLocation | null;
  private uN: WebGLUniformLocation | null;
  private uStrength: WebGLUniformLocation | null;
  private hasBase = false;
  private hasLut = false;
  private strength = 1;

  constructor(private canvas: HTMLCanvasElement) {
    const gl = canvas.getContext("webgl2", { premultipliedAlpha: false, antialias: false });
    if (!gl) throw new Error("WebGL2 不可用");
    this.gl = gl;
    const vs = compile(gl, gl.VERTEX_SHADER, VERT);
    const fs = compile(gl, gl.FRAGMENT_SHADER, FRAG);
    const prog = gl.createProgram()!;
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      throw new Error(`program 链接失败: ${gl.getProgramInfoLog(prog)}`);
    }
    this.prog = prog;
    gl.useProgram(prog);

    // 全屏三角条带
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const aPos = gl.getAttribLocation(prog, "aPos");
    gl.enableVertexAttribArray(aPos);
    gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 0, 0);

    this.baseTex = gl.createTexture()!;
    this.lutTex = gl.createTexture()!;
    this.uBase = gl.getUniformLocation(prog, "uBase");
    this.uLut = gl.getUniformLocation(prog, "uLut");
    this.uN = gl.getUniformLocation(prog, "uN");
    this.uStrength = gl.getUniformLocation(prog, "uStrength");
    gl.uniform1i(this.uBase, 0);
    gl.uniform1i(this.uLut, 1);
  }

  /** 载入基线图（后端返回的「未施加点运算」JPEG）。 */
  async setBaseImage(src: string): Promise<void> {
    const img = await loadImage(src);
    const gl = this.gl;
    this.canvas.width = img.naturalWidth;
    this.canvas.height = img.naturalHeight;
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, this.baseTex);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, 1);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    this.hasBase = true;
  }

  /** 上传 3D LUT（RGB8，n×n×n）。 */
  setLut(lut: LutData): void {
    const gl = this.gl;
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_3D, this.lutTex);
    gl.texImage3D(
      gl.TEXTURE_3D, 0, gl.RGB8, lut.n, lut.n, lut.n, 0, gl.RGB, gl.UNSIGNED_BYTE, lut.bytes,
    );
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_WRAP_R, gl.CLAMP_TO_EDGE);
    gl.uniform1f(this.uN, lut.n);
    this.hasLut = true;
  }

  /** 强度 0..1（与原图混合，等价后端的 apply_cube strength）。 */
  setStrength(s: number): void {
    this.strength = Math.max(0, Math.min(1, s));
  }

  render(): void {
    if (!this.hasBase || !this.hasLut) return;
    const gl = this.gl;
    gl.viewport(0, 0, this.canvas.width, this.canvas.height);
    gl.useProgram(this.prog);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, this.baseTex);
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_3D, this.lutTex);
    gl.uniform1f(this.uStrength, this.strength);
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  }

  dispose(): void {
    const gl = this.gl;
    gl.deleteTexture(this.baseTex);
    gl.deleteTexture(this.lutTex);
    gl.deleteProgram(this.prog);
  }
}

function loadImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("基线图载入失败"));
    img.src = src;
  });
}
