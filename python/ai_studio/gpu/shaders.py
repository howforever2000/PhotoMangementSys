"""WGSL 着色器源码（全部内联常量，不做 data 文件 —— 规避 PyInstaller 打包 data 丢失）。

约定（所有 kernel 一致）：
  - 像素缓冲区是 packed u32：R | G<<8 | B<<16 | 255<<24；
  - dispatch 网格 (8, 8, 1)，边界自行判断；
  - LUT 是 3D 纹理 rgba16float + 线性 sampler，坐标是「texel 中心」口径
    `(v*(N-1)+0.5)/N`，与 CPU 三线性插值逐格对齐；
  - 半分辨率/四分之一分辨率标量场（光晕 / 肤色蒙版 / 颗粒）用 storage buffer 上传，
    放大时在 shader 里复刻 CPU 的 `_up4_smooth`（repeat 4 + 可分离 1-2-1 平滑 +
    边缘 clamp），保证与 numpy 同口径。
"""

# ---------------------------------------------------------------- 步进抽样（分析用）
# 从驻留的 packed RGBA 像素缓冲抽 `[::stride, ::stride]` 小图（与 numpy 切片同口径），
# 供 `film_engine.analyze_sample` / `autograde._analyze_small` 在 GPU 会话中使用。
WGSL_EXTRACT_SAMPLE = """
struct Smp { sw: u32, sh: u32, stride: u32, w: u32 };
@group(0) @binding(0) var<uniform> X: Smp;
@group(0) @binding(1) var<storage, read> x_src: array<u32>;
@group(0) @binding(2) var<storage, read_write> x_dst: array<u32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= X.sw || gid.y >= X.sh) { return; }
  let sy = gid.y * X.stride;
  let sx = gid.x * X.stride;
  x_dst[gid.y * X.sw + gid.x] = x_src[sy * X.w + sx];
}
"""

# ---------------------------------------------------------------- 通用 3D LUT 查表
WGSL_LUT_APPLY = """
struct Params {
  w: u32, h: u32, lut_n: u32, pad0: u32,
  strength: f32, pad1: f32, pad2: f32, pad3: f32,
};
@group(0) @binding(0) var<uniform> P: Params;
@group(0) @binding(1) var<storage, read> src: array<u32>;
@group(0) @binding(2) var<storage, read_write> dst: array<u32>;
@group(0) @binding(3) var lut_tex: texture_3d<f32>;
@group(0) @binding(4) var lut_smp: sampler;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= P.w || gid.y >= P.h) { return; }
  let i = gid.y * P.w + gid.x;
  let px = src[i];
  let c = vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u)) / 255.0;
  let n = f32(P.lut_n);
  let uv = (c * (n - 1.0) + vec3<f32>(0.5)) / n;
  let o = textureSampleLevel(lut_tex, lut_smp, uv, 0.0).rgb;
  let mixed = mix(c, o, P.strength);
  let q = vec3<u32>(floor(clamp(mixed * 255.0 + 0.5, vec3<f32>(0.0), vec3<f32>(255.0))));
  dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

# ---------------------------------------------------------------- 通用单通道盒式模糊
# 给 clarity 的 1/4 图细节带、祛痘/磨皮、relight.low_pass 共用。
# 一行（或一列）一个线程，沿行/列做滑窗求和：
#   mode 0（edge）  : 边缘复制填充（= film_engine._box / blemish.blur_f；窗口宽恒为 2r+1）
#   mode 1（shrink）: 边缘收缩窗口（= relight._box1d_last；分母是实际窗口长度）
WGSL_BOX = """
struct BlurP { w: u32, h: u32, r: u32, mode: u32 };
@group(0) @binding(0) var<uniform> B: BlurP;
@group(0) @binding(1) var<storage, read> b_src: array<f32>;
@group(0) @binding(2) var<storage, read_write> b_dst: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn rows(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= B.h) { return; }
  let n = i32(B.w);
  let r = i32(B.r);
  let base = gid.x * B.w;
  var s = 0.0;
  var cnt = 1.0;
  if (B.mode == 0u) {
    for (var k: i32 = -r; k <= r; k = k + 1) {
      s = s + b_src[base + u32(clamp(k, 0, n - 1))];
    }
    cnt = f32(2 * r + 1);
  } else {
    // shrink 口径 = relight._box1d_last 的**现有**行为：右端上界是 min(i+r+1, n-1)
    // （比标准窗口多含一个元素），分母是 min(i+r+1, n) - max(i-r, 0)。
    // 宁可先逐位对齐现有 CPU 行为，不在“加速”里静默改人脸打光的观感。
    let hi0 = min(r + 1, n - 1);
    for (var k: i32 = 0; k <= hi0; k = k + 1) {
      s = s + b_src[base + u32(k)];
    }
    cnt = f32(min(r + 1, n));
  }
  b_dst[base] = s / cnt;
  for (var i: i32 = 1; i < n; i = i + 1) {
    // 每 32 像素重算一次窗口和：滑窗加减在 f32 上跑上千像素会累积漂移。
    if (i % 32 == 0) {
      s = 0.0;
      if (B.mode == 0u) {
        for (var k: i32 = -r; k <= r; k = k + 1) {
          s = s + b_src[base + u32(clamp(i + k, 0, n - 1))];
        }
      } else {
        let lo = max(0, i - r);
        let hi = min(i + r + 1, n - 1);
        for (var k: i32 = lo; k <= hi; k = k + 1) {
          s = s + b_src[base + u32(k)];
        }
      }
    } else if (B.mode == 0u) {
      let rem = clamp(i - 1 - r, 0, n - 1);
      let add = clamp(i + r, 0, n - 1);
      s = s - b_src[base + u32(rem)] + b_src[base + u32(add)];
    } else {
      if (i - 1 - r >= 0) { s = s - b_src[base + u32(i - 1 - r)]; }
      if (i + r + 1 <= n - 1) { s = s + b_src[base + u32(i + r + 1)]; }
    }
    if (B.mode != 0u) { cnt = f32(min(i + r + 1, n) - max(0, i - r)); }
    b_dst[base + u32(i)] = s / cnt;
  }
}

@compute @workgroup_size(64, 1, 1)
fn cols(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= B.w) { return; }
  let n = i32(B.h);
  let r = i32(B.r);
  let x = gid.x;
  let stride = B.w;
  var s = 0.0;
  var cnt = 1.0;
  if (B.mode == 0u) {
    for (var k: i32 = -r; k <= r; k = k + 1) {
      s = s + b_src[u32(clamp(k, 0, n - 1)) * stride + x];
    }
    cnt = f32(2 * r + 1);
  } else {
    let hi0 = min(r + 1, n - 1);
    for (var k: i32 = 0; k <= hi0; k = k + 1) {
      s = s + b_src[u32(k) * stride + x];
    }
    cnt = f32(min(r + 1, n));
  }
  b_dst[x] = s / cnt;
  for (var i: i32 = 1; i < n; i = i + 1) {
    if (i % 32 == 0) {
      s = 0.0;
      if (B.mode == 0u) {
        for (var k: i32 = -r; k <= r; k = k + 1) {
          s = s + b_src[u32(clamp(i + k, 0, n - 1)) * stride + x];
        }
      } else {
        let lo = max(0, i - r);
        let hi = min(i + r + 1, n - 1);
        for (var k: i32 = lo; k <= hi; k = k + 1) {
          s = s + b_src[u32(k) * stride + x];
        }
      }
    } else if (B.mode == 0u) {
      let rem = clamp(i - 1 - r, 0, n - 1);
      let add = clamp(i + r, 0, n - 1);
      s = s - b_src[u32(rem) * stride + x] + b_src[u32(add) * stride + x];
    } else {
      if (i - 1 - r >= 0) { s = s - b_src[u32(i - 1 - r) * stride + x]; }
      if (i + r + 1 <= n - 1) { s = s + b_src[u32(i + r + 1) * stride + x]; }
    }
    if (B.mode != 0u) { cnt = f32(min(i + r + 1, n) - max(0, i - r)); }
    b_dst[u32(i) * stride + x] = s / cnt;
  }
}
"""

# clarity：1/4 图 rgb → 亮度 ls（点运算，1 线程/像素）
WGSL_CLARITY_LS = """
const LUMA = vec3<f32>(0.2126, 0.7152, 0.0722);
struct LsP { w: u32, h: u32 };
@group(0) @binding(0) var<uniform> L: LsP;
@group(0) @binding(1) var<storage, read> l_small: array<f32>;
@group(0) @binding(2) var<storage, read_write> l_ls: array<f32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= L.w || gid.y >= L.h) { return; }
  let j = gid.y * L.w + gid.x;
  let c = vec3<f32>(l_small[j * 4u], l_small[j * 4u + 1u], l_small[j * 4u + 2u]);
  l_ls[j] = dot(c, LUMA);
}
"""

# clarity：band = 0.45*ls + 0.55*base - mid（对应 clarity._detail_band）
WGSL_BAND_MIX = """
struct BmP { n: u32, pad0: u32, pad1: u32, pad2: u32 };
@group(0) @binding(0) var<uniform> M: BmP;
@group(0) @binding(1) var<storage, read> m_ls: array<f32>;
@group(0) @binding(2) var<storage, read> m_base: array<f32>;
@group(0) @binding(3) var<storage, read> m_mid: array<f32>;
@group(0) @binding(4) var<storage, read_write> m_band: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= M.n) { return; }
  let i = gid.x;
  m_band[i] = 0.45 * m_ls[i] + 0.55 * m_base[i] - m_mid[i];
}
"""

# ---------------------------------------------------------------- 四通道盒式模糊
# 给 skin_apply 用：Lab / RGB 按 vec4 交错存（每像素 4 个 f32），三个通道一趟模糊完，
# dispatch 数比单通道×3 少三分之二。只支持 mode 0（边缘复制）。
WGSL_BOX4 = """
struct BlurP { w: u32, h: u32, r: u32, pad: u32 };
@group(0) @binding(0) var<uniform> B: BlurP;
@group(0) @binding(1) var<storage, read> b_src: array<f32>;
@group(0) @binding(2) var<storage, read_write> b_dst: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn rows(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= B.h) { return; }
  let n = i32(B.w);
  let r = i32(B.r);
  let rowbase = gid.x * B.w;
  var s = vec4<f32>(0.0);
  for (var k: i32 = -r; k <= r; k = k + 1) {
    let off = (rowbase + u32(clamp(k, 0, n - 1))) * 4u;
    s = s + vec4<f32>(b_src[off], b_src[off + 1u], b_src[off + 2u], b_src[off + 3u]);
  }
  let cnt = f32(2 * r + 1);
  var ob = rowbase * 4u;
  b_dst[ob] = s.x / cnt; b_dst[ob + 1u] = s.y / cnt;
  b_dst[ob + 2u] = s.z / cnt; b_dst[ob + 3u] = s.w / cnt;
  for (var i: i32 = 1; i < n; i = i + 1) {
    let ro = (rowbase + u32(clamp(i - 1 - r, 0, n - 1))) * 4u;
    let ao = (rowbase + u32(clamp(i + r, 0, n - 1))) * 4u;
    s = s - vec4<f32>(b_src[ro], b_src[ro + 1u], b_src[ro + 2u], b_src[ro + 3u])
          + vec4<f32>(b_src[ao], b_src[ao + 1u], b_src[ao + 2u], b_src[ao + 3u]);
    ob = (rowbase + u32(i)) * 4u;
    b_dst[ob] = s.x / cnt; b_dst[ob + 1u] = s.y / cnt;
    b_dst[ob + 2u] = s.z / cnt; b_dst[ob + 3u] = s.w / cnt;
  }
}

@compute @workgroup_size(64, 1, 1)
fn cols(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= B.w) { return; }
  let n = i32(B.h);
  let r = i32(B.r);
  let x = gid.x * 4u;
  let stride = B.w * 4u;
  var s = vec4<f32>(0.0);
  for (var k: i32 = -r; k <= r; k = k + 1) {
    let off = u32(clamp(k, 0, n - 1)) * stride + x;
    s = s + vec4<f32>(b_src[off], b_src[off + 1u], b_src[off + 2u], b_src[off + 3u]);
  }
  let cnt = f32(2 * r + 1);
  b_dst[x] = s.x / cnt; b_dst[x + 1u] = s.y / cnt;
  b_dst[x + 2u] = s.z / cnt; b_dst[x + 3u] = s.w / cnt;
  for (var i: i32 = 1; i < n; i = i + 1) {
    let ro = u32(clamp(i - 1 - r, 0, n - 1)) * stride + x;
    let ao = u32(clamp(i + r, 0, n - 1)) * stride + x;
    s = s - vec4<f32>(b_src[ro], b_src[ro + 1u], b_src[ro + 2u], b_src[ro + 3u])
          + vec4<f32>(b_src[ao], b_src[ao + 1u], b_src[ao + 2u], b_src[ao + 3u]);
    let ob = u32(i) * stride + x;
    b_dst[ob] = s.x / cnt; b_dst[ob + 1u] = s.y / cnt;
    b_dst[ob + 2u] = s.z / cnt; b_dst[ob + 3u] = s.w / cnt;
  }
}
"""

# ---------------------------------------------------------------- 点运算 / Lab 辅助
# 与 colortransfer.rgb_to_lab / lab_to_rgb 逐式对齐（矩阵/白点/分段函数同值）。
LAB_WGSL_FUNCS = """
const D3 = 0.008856451679035631;

fn srgb_dec1(x: f32) -> f32 {
  return select(pow((x + 0.055) / 1.055, 2.4), x / 12.92, x <= 0.04045);
}

fn srgb_enc1(x: f32) -> f32 {
  let c = clamp(x, 0.0, 1.0);
  return select(1.055 * pow(c, 0.4166666666666667) - 0.055, c * 12.92, c <= 0.0031308);
}

fn cbrt1(t: f32) -> f32 {
  if (t <= 0.0) { return 0.0; }
  return pow(t, 0.3333333333333333);
}

// u8 RGB → CIELAB（L,a,b）
fn rgb_u8_to_lab(r8: f32, g8: f32, b8: f32) -> vec3<f32> {
  let lin = vec3<f32>(srgb_dec1(r8 / 255.0), srgb_dec1(g8 / 255.0), srgb_dec1(b8 / 255.0));
  let X = (0.4124564 * lin.r + 0.3575761 * lin.g + 0.1804375 * lin.b) / 0.95047;
  let Y = 0.2126729 * lin.r + 0.7151522 * lin.g + 0.0721750 * lin.b;
  let Z = (0.0193339 * lin.r + 0.1191920 * lin.g + 0.9503041 * lin.b) / 1.08883;
  let fx = select(X / (3.0 * 0.20689655172413793 * 0.20689655172413793) + 0.13793103448275862,
                  cbrt1(X), X > D3);
  let fy = select(Y / (3.0 * 0.20689655172413793 * 0.20689655172413793) + 0.13793103448275862,
                  cbrt1(Y), Y > D3);
  let fz = select(Z / (3.0 * 0.20689655172413793 * 0.20689655172413793) + 0.13793103448275862,
                  cbrt1(Z), Z > D3);
  return vec3<f32>(116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz));
}

fn finv1(t: f32) -> f32 {
  return select(3.0 * 0.20689655172413793 * 0.20689655172413793 * (t - 0.13793103448275862),
                t * t * t, t > 0.20689655172413793);
}

// CIELAB → sRGB 浮点（0..1，未量化；调用方自行 *255+0.5 取整）
fn lab_to_srgb(lab: vec3<f32>) -> vec3<f32> {
  let fy = (lab.x + 16.0) / 116.0;
  let fx = fy + lab.y / 500.0;
  let fz = fy - lab.z / 200.0;
  let X = finv1(fx) * 0.95047;
  let Y = finv1(fy);
  let Z = finv1(fz) * 1.08883;
  let lr = 3.240454912185669 * X - 1.5371389389038086 * Y - 0.4985315799713135 * Z;
  let lg = -0.969266414642334 * X + 1.8760108947753906 * Y + 0.041556086391210556 * Z;
  let lb = 0.055643416941165924 * X - 0.20402584969997406 * Y + 1.057225227355957 * Z;
  return vec3<f32>(srgb_enc1(lr), srgb_enc1(lg), srgb_enc1(lb));
}
"""

WGSL_LAB_SPLIT = LAB_WGSL_FUNCS + """
struct Sz { w: u32, h: u32, pad0: u32, pad1: u32 };
@group(0) @binding(0) var<uniform> Z: Sz;
@group(0) @binding(1) var<storage, read> s_src: array<u32>;
@group(0) @binding(2) var<storage, read_write> s_lab: array<f32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= Z.w || gid.y >= Z.h) { return; }
  let i = gid.y * Z.w + gid.x;
  let px = s_src[i];
  let lab = rgb_u8_to_lab(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u));
  let o = i * 4u;
  s_lab[o] = lab.x; s_lab[o + 1u] = lab.y; s_lab[o + 2u] = lab.z; s_lab[o + 3u] = 0.0;
}
"""

WGSL_RGB_SPLIT = """
struct Sz { w: u32, h: u32, pad0: u32, pad1: u32 };
@group(0) @binding(0) var<uniform> Z: Sz;
@group(0) @binding(1) var<storage, read> r_src: array<u32>;
@group(0) @binding(2) var<storage, read_write> r_dst: array<f32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= Z.w || gid.y >= Z.h) { return; }
  let i = gid.y * Z.w + gid.x;
  let px = r_src[i];
  let o = i * 4u;
  r_dst[o] = f32(px & 255u);
  r_dst[o + 1u] = f32((px >> 8u) & 255u);
  r_dst[o + 2u] = f32((px >> 16u) & 255u);
  r_dst[o + 3u] = 0.0;
}
"""

# 祛痘：残差 = Lab - 局部均值（只算 L/a 两路）
WGSL_BLEMISH_RESID = """
struct Np { n: u32, pad0: u32, pad1: u32, pad2: u32 };
@group(0) @binding(0) var<uniform> N: Np;
@group(0) @binding(1) var<storage, read> r_lab: array<f32>;
@group(0) @binding(2) var<storage, read> r_loc: array<f32>;
@group(0) @binding(3) var<storage, read_write> r_res: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= N.n) { return; }
  let o = gid.x * 4u;
  r_res[o] = r_lab[o] - r_loc[o];
  r_res[o + 1u] = r_lab[o + 1u] - r_loc[o + 1u];
  r_res[o + 2u] = 0.0;
  r_res[o + 3u] = 0.0;
}
"""

# 祛痘：判据 → smoothstep 通过量 → 乘掩码
WGSL_BLEMISH_SCORE = """
struct Np { n: u32, pad0: u32, pad1: u32, pad2: u32 };
@group(0) @binding(0) var<uniform> N: Np;
@group(0) @binding(1) var<storage, read> c_coh: array<f32>;
@group(0) @binding(2) var<storage, read> c_mask: array<f32>;
@group(0) @binding(3) var<storage, read_write> c_alpha: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= N.n) { return; }
  let i = gid.x;
  let coh_l = c_coh[i * 4u];
  let coh_a = c_coh[i * 4u + 1u];
  let red = clamp(coh_a / 3.0, 0.0, 1.0);
  let dark = clamp(-coh_l / 4.5, 0.0, 1.0);
  let bright = clamp(coh_l / 7.0, 0.0, 1.0);
  let score = clamp(max(red, max(dark, bright)), 0.0, 1.0);
  let sm = score * score * (3.0 - 2.0 * score);
  c_alpha[i] = sm * clamp(c_mask[i], 0.0, 1.0);
}
"""

# 祛痘：alpha = blur(mask*score) * mask * amt；edge = blur(mask) * mask
WGSL_BLEMISH_FINISH = """
struct Fp { n: u32, pad0: u32, pad1: u32, pad2: u32, amt: f32, pad3: f32, pad4: f32, pad5: f32 };
@group(0) @binding(0) var<uniform> F: Fp;
@group(0) @binding(1) var<storage, read> f_alpha_blur: array<f32>;
@group(0) @binding(2) var<storage, read> f_mask_blur: array<f32>;
@group(0) @binding(3) var<storage, read> f_mask: array<f32>;
@group(0) @binding(4) var<storage, read_write> f_alpha: array<f32>;
@group(0) @binding(5) var<storage, read_write> f_edge: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= F.n) { return; }
  let i = gid.x;
  let m = clamp(f_mask[i], 0.0, 1.0);
  f_alpha[i] = f_alpha_blur[i] * m * F.amt;
  f_edge[i] = f_mask_blur[i] * m;
}
"""

# 祛痘：Lab 回归 → Lab→sRGB（u8 量化）→ 按 edge 贴回原图
WGSL_BLEMISH_APPLY = LAB_WGSL_FUNCS + """
struct Apl { w: u32, h: u32, pad0: u32, pad1: u32 };
@group(0) @binding(0) var<uniform> P: Apl;
@group(0) @binding(1) var<storage, read> a_src: array<u32>;
@group(0) @binding(2) var<storage, read> a_lab: array<f32>;
@group(0) @binding(3) var<storage, read> a_loc: array<f32>;
@group(0) @binding(4) var<storage, read> a_alpha: array<f32>;
@group(0) @binding(5) var<storage, read> a_edge: array<f32>;
@group(0) @binding(6) var<storage, read_write> a_dst: array<u32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= P.w || gid.y >= P.h) { return; }
  let i = gid.y * P.w + gid.x;
  let o = i * 4u;
  let alpha = a_alpha[i];
  let edge = clamp(a_edge[i], 0.0, 1.0);
  let l2 = a_lab[o] + (a_loc[o] - a_lab[o]) * alpha;
  let a2 = a_lab[o + 1u] + (a_loc[o + 1u] - a_lab[o + 1u]) * alpha * 1.1;
  let b2 = a_lab[o + 2u] + (a_loc[o + 2u] - a_lab[o + 2u]) * alpha;
  let srgb = lab_to_srgb(vec3<f32>(l2, a2, b2));
  let fixed = floor(clamp(srgb, vec3<f32>(0.0), vec3<f32>(1.0)) * 255.0 + 0.5);
  let px = a_src[i];
  let src = vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u));
  let out = floor(clamp(src * (1.0 - edge) + fixed * edge + 0.5, vec3<f32>(0.0), vec3<f32>(255.0)));
  let q = vec3<u32>(out);
  a_dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

# 磨皮：high = src - low；smoothed = low + high * (keep + (1-keep)*(1-s))
WGSL_SKIN_BASE = """
struct Sp { n: u32, pad0: u32, pad1: u32, pad2: u32,
            keep_eff: f32, pad3: f32, pad4: f32, pad5: f32 };
@group(0) @binding(0) var<uniform> S: Sp;
@group(0) @binding(1) var<storage, read> s_src: array<f32>;
@group(0) @binding(2) var<storage, read> s_low: array<f32>;
@group(0) @binding(3) var<storage, read_write> s_high: array<f32>;
@group(0) @binding(4) var<storage, read_write> s_smooth: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= S.n) { return; }
  let o = gid.x * 4u;
  for (var c: u32 = 0u; c < 3u; c = c + 1u) {
    let src = s_src[o + c];
    let low = s_low[o + c];
    let high = src - low;
    s_high[o + c] = high;
    s_smooth[o + c] = low + high * S.keep_eff;
  }
  s_high[o + 3u] = 0.0;
  s_smooth[o + 3u] = 0.0;
}
"""

# 磨皮：smoothed += (high - blur(high)) * (keep*0.20)（毛孔级高频回注）
WGSL_SKIN_FINE = """
struct Sp { n: u32, pad0: u32, pad1: u32, pad2: u32,
            coef: f32, pad3: f32, pad4: f32, pad5: f32 };
@group(0) @binding(0) var<uniform> S: Sp;
@group(0) @binding(1) var<storage, read> s_high: array<f32>;
@group(0) @binding(2) var<storage, read> s_high_blur: array<f32>;
@group(0) @binding(3) var<storage, read_write> s_smooth: array<f32>;

@compute @workgroup_size(64, 1, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= S.n) { return; }
  let o = gid.x * 4u;
  for (var c: u32 = 0u; c < 3u; c = c + 1u) {
    let fine = s_high[o + c] - s_high_blur[o + c];
    s_smooth[o + c] = s_smooth[o + c] + fine * S.coef;
  }
}
"""

# 磨皮：按 alpha*scale 把 smoothed 贴回原图
WGSL_SKIN_OUT = """
struct Sp { w: u32, h: u32, pad0: u32, pad1: u32,
            scale: f32, pad2: f32, pad3: f32, pad4: f32 };
@group(0) @binding(0) var<uniform> S: Sp;
@group(0) @binding(1) var<storage, read> o_src: array<u32>;
@group(0) @binding(2) var<storage, read> o_smooth: array<f32>;
@group(0) @binding(3) var<storage, read> o_alpha: array<f32>;
@group(0) @binding(4) var<storage, read_write> o_dst: array<u32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= S.w || gid.y >= S.h) { return; }
  let i = gid.y * S.w + gid.x;
  let alpha = o_alpha[i] * S.scale;
  let px = o_src[i];
  let src = vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u));
  let s = vec3<f32>(o_smooth[i * 4u], o_smooth[i * 4u + 1u], o_smooth[i * 4u + 2u]);
  let out = floor(clamp(src * (1.0 - alpha) + s * alpha + 0.5, vec3<f32>(0.0), vec3<f32>(255.0)));
  let q = vec3<u32>(out);
  o_dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

# ---------------------------------------------------------------- 液化重采样（facewarp._remap）
WGSL_REMAP = """
struct RP { w: u32, h: u32, pad0: u32, pad1: u32 };
@group(0) @binding(0) var<uniform> R: RP;
@group(0) @binding(1) var<storage, read> r_src: array<u32>;
@group(0) @binding(2) var<storage, read> r_dx: array<f32>;
@group(0) @binding(3) var<storage, read> r_dy: array<f32>;
@group(0) @binding(4) var<storage, read_write> r_dst: array<u32>;

fn px_at(x: i32, y: i32, w: u32) -> vec3<f32> {
  let p = r_src[u32(y) * w + u32(x)];
  return vec3<f32>(f32(p & 255u), f32((p >> 8u) & 255u), f32((p >> 16u) & 255u));
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= R.w || gid.y >= R.h) { return; }
  let i = gid.y * R.w + gid.x;
  let sx = clamp(f32(gid.x) + r_dx[i], 0.0, f32(R.w) - 1.001);
  let sy = clamp(f32(gid.y) + r_dy[i], 0.0, f32(R.h) - 1.001);
  let ix = i32(floor(sx));
  let iy = i32(floor(sy));
  let fx = sx - f32(ix);
  let fy = sy - f32(iy);
  let c00 = px_at(ix, iy, R.w);
  let c10 = px_at(ix + 1, iy, R.w);
  let c01 = px_at(ix, iy + 1, R.w);
  let c11 = px_at(ix + 1, iy + 1, R.w);
  let v = c00 * (1.0 - fx) * (1.0 - fy) + c10 * fx * (1.0 - fy)
        + c01 * (1.0 - fx) * fy + c11 * fx * fy;
  let q = vec3<u32>(floor(clamp(v + 0.5, vec3<f32>(0.0), vec3<f32>(255.0))));
  r_dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

# ---------------------------------------------------------------- 肤色校正（skintone.correct_region）
WGSL_SKINTONE_APPLY = LAB_WGSL_FUNCS + """
struct StP {
  w: u32, h: u32, pad0: u32, pad1: u32,
  dh: f32, dax: f32, day: f32, da: f32,
  t_w: f32, brighten: f32, cheek_on: f32, pad2: f32,
  c_low: f32, l_safe: f32, l_full: f32, l_dark_safe: f32,
  l_dark_full: f32, w_gain: f32, w_shadow: f32, w_chroma_ratio: f32,
  gamut_eps: f32, lift: f32, lift_gain: f32, l_lift_lo: f32,
  l_lift_hi: f32, l_lift_knee: f32, l_lift_ceil: f32, pad3: f32,
};
@group(0) @binding(0) var<uniform> P: StP;
@group(0) @binding(1) var<storage, read> t_src: array<u32>;
@group(0) @binding(2) var<storage, read> t_lab: array<f32>;
@group(0) @binding(3) var<storage, read> t_alpha: array<f32>;
@group(0) @binding(4) var<storage, read> t_cheek: array<f32>;
@group(0) @binding(5) var<storage, read_write> t_dst: array<u32>;

fn finv_st(t: f32) -> f32 {
  return select(3.0 * 0.20689655172413793 * 0.20689655172413793 * (t - 0.13793103448275862),
                t * t * t, t > 0.20689655172413793);
}

fn in_gamut(l: f32, a: f32, b: f32, eps: f32) -> bool {
  let fy = (l + 16.0) / 116.0;
  let fx = fy + a / 500.0;
  let fz = fy - b / 200.0;
  let X = finv_st(fx) * 0.95047;
  let Y = finv_st(fy);
  let Z = finv_st(fz) * 1.08883;
  let r = 3.240454912185669 * X - 1.5371389389038086 * Y - 0.4985315799713135 * Z;
  let g = -0.969266414642334 * X + 1.8760108947753906 * Y + 0.041556086391210556 * Z;
  let bl = 0.055643416941165924 * X - 0.20402584969997406 * Y + 1.057225227355957 * Z;
  let lo = -eps;
  let hi = 1.0 + eps;
  return r >= lo && r <= hi && g >= lo && g <= hi && bl >= lo && bl <= hi;
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= P.w || gid.y >= P.h) { return; }
  let i = gid.y * P.w + gid.x;
  let o = i * 4u;
  let L = t_lab[o];
  let a = t_lab[o + 1u];
  let b = t_lab[o + 2u];
  let C = sqrt(a * a + b * b);
  let confident = C >= P.c_low;
  let h2 = degrees(atan2(b, a)) + select(0.0, P.dh, confident);
  let hr = h2 * 0.017453292519943295;
  var rot_a = C * cos(hr);
  var rot_b = C * sin(hr);
  if (P.t_w > 1e-3) {
    let keep = select(1.0, 1.0 - P.t_w * P.w_chroma_ratio, confident);
    rot_a = rot_a * keep;
    rot_b = rot_b * keep;
  }
  var a2 = rot_a + select(0.0, P.dax, confident);
  var b2 = rot_b + select(0.0, P.day, confident);
  if (P.cheek_on > 0.5) {
    a2 = a2 + P.da * t_cheek[i];
  }
  var L2 = L;
  if (P.brighten > 1e-3) {
    let w = clamp((P.l_safe - L) / max(P.l_safe - P.l_full, 1.0), 0.0, 1.0);
    let shadow_w = clamp(1.0 - L / P.l_full, 0.0, 1.0);
    let boost = P.brighten * P.t_w * P.w_shadow * shadow_w;
    L2 = clamp(L + P.brighten * P.w_gain * w + boost, 0.0, 100.0);
  } else if (P.brighten < -1e-3) {
    let w = clamp((L - P.l_dark_safe) / max(P.l_dark_full - P.l_dark_safe, 1.0), 0.0, 1.0);
    L2 = clamp(L + P.brighten * w, 0.0, 100.0);
  }
  if (P.lift > 1e-3) {
    let t_l = clamp((L2 - P.l_lift_lo) / max(P.l_lift_hi - P.l_lift_lo, 1.0), 0.0, 1.0);
    let wl = t_l * t_l * (3.0 - 2.0 * t_l);
    let added = L2 + P.lift * P.lift_gain * wl;
    let span_l = max(P.l_lift_ceil - P.l_lift_knee, 1.0);
    if (added > P.l_lift_knee) {
      L2 = clamp(P.l_lift_knee + span_l * (1.0 - exp(-(added - P.l_lift_knee) / span_l)), 0.0, 100.0);
    } else {
      L2 = clamp(added, 0.0, 100.0);
    }
  }
  var sc = 1.0;
  if (!in_gamut(L2, a2, b2, P.gamut_eps)) {
    var lo = 0.0;
    var hi = 1.0;
    for (var k: i32 = 0; k < 8; k = k + 1) {
      let mid = (lo + hi) * 0.5;
      if (in_gamut(L2, a2 * mid, b2 * mid, P.gamut_eps)) { lo = mid; } else { hi = mid; }
    }
    sc = lo;
  }
  let srgb = lab_to_srgb(vec3<f32>(L2, a2 * sc, b2 * sc));
  let fixed = floor(clamp(srgb, vec3<f32>(0.0), vec3<f32>(1.0)) * 255.0 + 0.5);
  let px = t_src[i];
  let src = vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u));
  let alpha = t_alpha[i];
  let out = floor(clamp(src * (1.0 - alpha) + fixed * alpha + 0.5, vec3<f32>(0.0), vec3<f32>(255.0)));
  let q = vec3<u32>(out);
  t_dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

# ---------------------------------------------------------------- 胶片：prep（1/4 图）
# 从全分辨率 u8 读，输出：
#   lins[4*j] = _down4(clip(lin,0,1))        （肤色蒙版输入，lin 为白平衡后线性光）
#   ys[j]     = _down4(luma(lin))            （曝光统计 + 光晕 FFT 输入）
WGSL_FILM_PREP = """
const LUMA = vec3<f32>(0.2126, 0.7152, 0.0722);

struct PrepP {
  w: u32, h: u32, w4: u32, h4: u32,
  wb_r: f32, wb_g: f32, wb_b: f32, pad0: f32,
};
@group(0) @binding(0) var<uniform> PP: PrepP;
@group(0) @binding(1) var<storage, read> p_src: array<u32>;
@group(0) @binding(2) var<storage, read> p_dec: array<f32>;
@group(0) @binding(3) var<storage, read_write> p_lins: array<f32>;
@group(0) @binding(4) var<storage, read_write> p_ys: array<f32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= PP.w4 || gid.y >= PP.h4) { return; }
  let wb = vec3<f32>(PP.wb_r, PP.wb_g, PP.wb_b);
  var sum_c = vec3<f32>(0.0);
  var sum_y = 0.0;
  let by = gid.y * 4u;
  let bx = gid.x * 4u;
  for (var dy: u32 = 0u; dy < 4u; dy = dy + 1u) {
    for (var dx: u32 = 0u; dx < 4u; dx = dx + 1u) {
      let i = (by + dy) * PP.w + (bx + dx);
      let px = p_src[i];
      let c8 = vec3<u32>(px & 255u, (px >> 8u) & 255u, (px >> 16u) & 255u);
      let lin = vec3<f32>(p_dec[c8.x], p_dec[c8.y], p_dec[c8.z]) * wb;
      sum_y = sum_y + dot(lin, LUMA);
      sum_c = sum_c + clamp(lin, vec3<f32>(0.0), vec3<f32>(1.0));
    }
  }
  let j = gid.y * PP.w4 + gid.x;
  let lins = sum_c / 16.0;
  p_lins[j * 4u + 0u] = lins.r;
  p_lins[j * 4u + 1u] = lins.g;
  p_lins[j * 4u + 2u] = lins.b;
  p_lins[j * 4u + 3u] = 0.0;
  p_ys[j] = sum_y / 16.0;
}
"""

# ---------------------------------------------------------------- 胶片：prep 2（含光晕）
# 光晕在 CPU 用 1/4 图 FFT 算完（低频量，GPU 不便做 FFT），这里把 1/4 图 glow
# 按 CPU 同款 `_up4_smooth` 放大到全分辨率、加到线性光上、clip 后再做 4×4 块平均，
# 得到与 `_down4(clip(lin_after_halation))` 对齐的蒙版输入。
WGSL_FILM_PREP_GLOW = """
const LUMA = vec3<f32>(0.2126, 0.7152, 0.0722);

struct PrepG {
  w: u32, h: u32, w4: u32, h4: u32,
  wb_r: f32, wb_g: f32, wb_b: f32, pad0: f32,
  tint_r: f32, tint_g: f32, tint_b: f32, pad1: f32,
};
@group(0) @binding(0) var<uniform> PG: PrepG;
@group(0) @binding(1) var<storage, read> g_src: array<u32>;
@group(0) @binding(2) var<storage, read> g_dec: array<f32>;
@group(0) @binding(3) var<storage, read> g_glow: array<f32>;
@group(0) @binding(4) var<storage, read_write> g_lins: array<f32>;

fn up4_glow(x: i32, y: i32, w: u32, h: u32, sw: u32, sh: u32) -> f32 {
  var acc = 0.0;
  for (var dy: i32 = -1; dy <= 1; dy = dy + 1) {
    let yy = clamp(y + dy, 0, i32(h) - 1);
    let sy = min(yy / 4, i32(sh) - 1);
    let wy = select(0.25, 0.5, dy == 0);
    for (var dx: i32 = -1; dx <= 1; dx = dx + 1) {
      let xx = clamp(x + dx, 0, i32(w) - 1);
      let sx = min(xx / 4, i32(sw) - 1);
      let wx = select(0.25, 0.5, dx == 0);
      acc = acc + wy * wx * g_glow[sy * i32(sw) + sx];
    }
  }
  return acc;
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= PG.w4 || gid.y >= PG.h4) { return; }
  let wb = vec3<f32>(PG.wb_r, PG.wb_g, PG.wb_b);
  let tint = vec3<f32>(PG.tint_r, PG.tint_g, PG.tint_b);
  var sum_c = vec3<f32>(0.0);
  let by = i32(gid.y * 4u);
  let bx = i32(gid.x * 4u);
  for (var dy: i32 = 0; dy < 4; dy = dy + 1) {
    for (var dx: i32 = 0; dx < 4; dx = dx + 1) {
      let x = bx + dx;
      let y = by + dy;
      let px = g_src[u32(y) * PG.w + u32(x)];
      let c8 = vec3<u32>(px & 255u, (px >> 8u) & 255u, (px >> 16u) & 255u);
      var lin = vec3<f32>(g_dec[c8.x], g_dec[c8.y], g_dec[c8.z]) * wb;
      let gv = up4_glow(x, y, PG.w, PG.h, PG.w4, PG.h4);
      lin = lin + tint * gv;
      sum_c = sum_c + clamp(lin, vec3<f32>(0.0), vec3<f32>(1.0));
    }
  }
  let j = gid.y * PG.w4 + gid.x;
  let lins = sum_c / 16.0;
  g_lins[j * 4u + 0u] = lins.r;
  g_lins[j * 4u + 1u] = lins.g;
  g_lins[j * 4u + 2u] = lins.b;
  g_lins[j * 4u + 3u] = 0.0;
}
"""

# ---------------------------------------------------------------- 胶片：主链（全分辨率一趟）
# 顺序与 film_render.film_array 一致：
#   decode → 白平衡 → (+光晕) → 胶片 3D LUT（含肤色保护双表混合）
#   → 配方颗粒（半分辨率场，CPU 同款 RNG 上传）→ L2 后调 3D LUT
#   → 量化 → 强度混合 → 黑白场还原（256 表）→ L2 颗粒（hash）→ 暗角 → 打包
WGSL_FILM_APPLY = """
const LUMA = vec3<f32>(0.2126, 0.7152, 0.0722);

struct ApplyP {
  w: u32, h: u32, lut_n: u32, flags: u32,
  strength: f32, grain_amt: f32, vignette: f32, l2_grain: f32,
  wb_r: f32, wb_g: f32, wb_b: f32, pad0: f32,
  tint_r: f32, tint_g: f32, tint_b: f32, pad1: f32,
  w4: u32, h4: u32, gw: u32, gh: u32,
  seed: u32, pad2: u32, pad3: u32, pad4: u32,
};
@group(0) @binding(0) var<uniform> A: ApplyP;
@group(0) @binding(1) var<storage, read> a_src: array<u32>;
@group(0) @binding(2) var<storage, read_write> a_dst: array<u32>;
@group(0) @binding(3) var lut_film: texture_3d<f32>;
@group(0) @binding(4) var lut_smp: sampler;
@group(0) @binding(5) var lut_film_b: texture_3d<f32>;
@group(0) @binding(6) var lut_grade: texture_3d<f32>;
@group(0) @binding(7) var<storage, read> a_dec: array<f32>;
@group(0) @binding(8) var<storage, read> a_glow: array<f32>;
@group(0) @binding(9) var<storage, read> a_mask: array<f32>;
@group(0) @binding(10) var<storage, read> a_grain: array<f32>;
@group(0) @binding(11) var<storage, read> a_bw: array<u32>;

// Naga 不允许把 storage 指针传进函数，用 which 选择器在一个函数里读三块场。
fn up4_read(which: i32, x: i32, y: i32, w: u32, h: u32, sw: u32, sh: u32) -> f32 {
  var acc = 0.0;
  for (var dy: i32 = -1; dy <= 1; dy = dy + 1) {
    let yy = clamp(y + dy, 0, i32(h) - 1);
    let sy = min(yy / 4, i32(sh) - 1);
    let wy = select(0.25, 0.5, dy == 0);
    for (var dx: i32 = -1; dx <= 1; dx = dx + 1) {
      let xx = clamp(x + dx, 0, i32(w) - 1);
      let sx = min(xx / 4, i32(sw) - 1);
      let wx = select(0.25, 0.5, dx == 0);
      let idx = sy * i32(sw) + sx;
      var v = 0.0;
      if (which == 0) { v = a_glow[idx]; }
      else if (which == 1) { v = a_mask[idx]; }
      else { v = a_grain[idx]; }
      acc = acc + wy * wx * v;
    }
  }
  return acc;
}

fn hash_u32(x: u32) -> u32 {
  var h = x;
  h = h ^ (h >> 16u);
  h = h * 0x7feb352du;
  h = h ^ (h >> 15u);
  h = h * 0x846ca68bu;
  h = h ^ (h >> 16u);
  return h;
}

fn rand01(seed: u32) -> f32 {
  return f32(hash_u32(seed) & 0xFFFFFFu) / 16777216.0;
}

// 近似标准正态（Box-Muller），给 L2 颗粒用：与 numpy 的 RNG 不同源，统计等价。
fn randn2(seed: u32) -> vec2<f32> {
  let u1 = max(rand01(seed), 1e-6);
  let u2 = rand01(seed ^ 0x9E3779B9u);
  let r = sqrt(-2.0 * log(u1));
  let a = 6.28318530718 * u2;
  return vec2<f32>(r * cos(a), r * sin(a));
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= A.w || gid.y >= A.h) { return; }
  let i = gid.y * A.w + gid.x;
  let px = a_src[i];
  let c8 = vec3<u32>(px & 255u, (px >> 8u) & 255u, (px >> 16u) & 255u);
  let rgb8 = vec3<f32>(f32(c8.x), f32(c8.y), f32(c8.z));
  var lin = vec3<f32>(a_dec[c8.x], a_dec[c8.y], a_dec[c8.z])
            * vec3<f32>(A.wb_r, A.wb_g, A.wb_b);
  if ((A.flags & 2u) != 0u) {
    let gv = up4_read(0, i32(gid.x), i32(gid.y), A.w, A.h, A.w4, A.h4);
    lin = lin + vec3<f32>(A.tint_r, A.tint_g, A.tint_b) * gv;
  }
  let u = sqrt(clamp(lin, vec3<f32>(0.0), vec3<f32>(1.0)));
  let n = f32(A.lut_n);
  let uv = (u * (n - 1.0) + vec3<f32>(0.5)) / n;
  var y = textureSampleLevel(lut_film, lut_smp, uv, 0.0).rgb;

  if ((A.flags & 1u) != 0u) {
    let m = clamp(up4_read(1, i32(gid.x), i32(gid.y), A.w, A.h, A.w4, A.h4), 0.0, 1.0);
    if (m > 0.02) {
      let yb = textureSampleLevel(lut_film_b, lut_smp, uv, 0.0).rgb;
      y = y + (yb - y) * m;
    }
  }

  if ((A.flags & 4u) != 0u) {
    let gn = up4_read(2, i32(gid.x), i32(gid.y), A.w, A.h, A.gw, A.gh);
    let l = dot(y, LUMA);
    let wgt = 4.0 * l * (1.0 - l);
    y = y + vec3<f32>(gn * wgt * A.grain_amt * 0.055);
  }

  if ((A.flags & 8u) != 0u) {
    let yc = clamp(y, vec3<f32>(0.0), vec3<f32>(1.0));
    let uv2 = (yc * (n - 1.0) + vec3<f32>(0.5)) / n;
    y = textureSampleLevel(lut_grade, lut_smp, uv2, 0.0).rgb;
  }

  let y8 = floor(clamp(y, vec3<f32>(0.0), vec3<f32>(1.0)) * 255.0 + 0.5);
  var v = mix(rgb8, y8, A.strength);
  v = floor(clamp(v, vec3<f32>(0.0), vec3<f32>(255.0)) + 0.5);
  var q = vec3<u32>(v);

  if ((A.flags & 16u) != 0u) {
    q = vec3<u32>(a_bw[q.x], a_bw[q.y], a_bw[q.z]);
  }

  if ((A.flags & 32u) != 0u) {
    let base = hash_u32(i * 3u + A.seed);
    let nv = randn2(base);
    let n3 = vec3<f32>(nv.x, nv.y, rand01(base ^ 0x51ED270Bu) * 2.0 - 1.0);
    let amp = A.l2_grain * 18.0;
    q = vec3<u32>(floor(clamp(vec3<f32>(q) + n3 * amp + 0.5, vec3<f32>(0.0), vec3<f32>(255.0))));
  }

  if ((A.flags & 64u) != 0u) {
    let xs = -1.0 + 2.0 * f32(gid.x) / f32(A.w - 1u);
    let ys = -1.0 + 2.0 * f32(gid.y) / f32(A.h - 1u);
    let d = sqrt(xs * xs + ys * ys) / 1.41421356237;
    let t = clamp((d - 0.35) / 0.65, 0.0, 1.0);
    let maskv = 1.0 - A.vignette * pow(t, 1.4);
    q = vec3<u32>(floor(clamp(vec3<f32>(q) * maskv + 0.5, vec3<f32>(0.0), vec3<f32>(255.0))));
  }

  a_dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

# ---------------------------------------------------------------- 局部层次（clarity）
# 第 1 步：全分辨率 u8 → 1/4 分辨率 rgb（对 _down4 的 4×4 块平均，按 /255 归一）
WGSL_CLARITY_DOWN = """
struct DownP { w: u32, h: u32, w4: u32, h4: u32 };
@group(0) @binding(0) var<uniform> DP: DownP;
@group(0) @binding(1) var<storage, read> d_src: array<u32>;
@group(0) @binding(2) var<storage, read_write> d_small: array<f32>;

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= DP.w4 || gid.y >= DP.h4) { return; }
  var acc = vec3<f32>(0.0);
  let by = gid.y * 4u;
  let bx = gid.x * 4u;
  for (var dy: u32 = 0u; dy < 4u; dy = dy + 1u) {
    for (var dx: u32 = 0u; dx < 4u; dx = dx + 1u) {
      let i = (by + dy) * DP.w + (bx + dx);
      let px = d_src[i];
      acc = acc + vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u));
    }
  }
  let j = gid.y * DP.w4 + gid.x;
  let v = acc / (16.0 * 255.0);
  d_small[j * 4u + 0u] = v.r;
  d_small[j * 4u + 1u] = v.g;
  d_small[j * 4u + 2u] = v.b;
  d_small[j * 4u + 3u] = 0.0;
}
"""

# 第 2 步：全分辨率合成 —— 细节带/肤色掩码都在 1/4 图算好上传，这里只做
#   delta = _up4_smooth(band)；wgt = smoothstep(...)*(1 - 0.65*skin)；ratio 回乘；
#   暗部兜底、高光收口、打包。与 clarity.apply_clarity 逐步同口径。
WGSL_CLARITY_APPLY = """
const LUMA = vec3<f32>(0.2126, 0.7152, 0.0722);

struct ClarityP {
  w: u32, h: u32, w4: u32, h4: u32,
  gain: f32, shadow_floor: f32, ceil: f32, skin_damp: f32,
  protect: u32, pad0: u32, pad1: u32, pad2: u32,
};
@group(0) @binding(0) var<uniform> CP: ClarityP;
@group(0) @binding(1) var<storage, read> c_src: array<u32>;
@group(0) @binding(2) var<storage, read_write> c_dst: array<u32>;
@group(0) @binding(3) var<storage, read> c_band: array<f32>;
@group(0) @binding(4) var<storage, read> c_skin: array<f32>;

fn up4_clarity(which: i32, x: i32, y: i32, w: u32, h: u32, sw: u32, sh: u32) -> f32 {
  var acc = 0.0;
  for (var dy: i32 = -1; dy <= 1; dy = dy + 1) {
    let yy = clamp(y + dy, 0, i32(h) - 1);
    let sy = min(yy / 4, i32(sh) - 1);
    let wy = select(0.25, 0.5, dy == 0);
    for (var dx: i32 = -1; dx <= 1; dx = dx + 1) {
      let xx = clamp(x + dx, 0, i32(w) - 1);
      let sx = min(xx / 4, i32(sw) - 1);
      let wx = select(0.25, 0.5, dx == 0);
      let idx = sy * i32(sw) + sx;
      var v = 0.0;
      if (which == 0) { v = c_band[idx]; } else { v = c_skin[idx]; }
      acc = acc + wy * wx * v;
    }
  }
  return acc;
}

fn sstep(x: f32, a: f32, b: f32) -> f32 {
  let t = clamp((x - a) / (b - a), 0.0, 1.0);
  return t * t * (3.0 - 2.0 * t);
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= CP.w || gid.y >= CP.h) { return; }
  let i = gid.y * CP.w + gid.x;
  let px = c_src[i];
  let rgb = vec3<f32>(f32(px & 255u), f32((px >> 8u) & 255u), f32((px >> 16u) & 255u)) / 255.0;
  let lum = dot(rgb, LUMA);
  let delta = up4_clarity(0, i32(gid.x), i32(gid.y), CP.w, CP.h, CP.w4, CP.h4);
  var wgt = sstep(lum, 0.06, 0.28) * (1.0 - sstep(lum, 0.80, 0.98));
  if (CP.protect != 0u) {
    let skin = up4_clarity(1, i32(gid.x), i32(gid.y), CP.w, CP.h, CP.w4, CP.h4);
    wgt = wgt * (1.0 - CP.skin_damp * skin);
  }
  var lum_new = lum + delta * (wgt * CP.gain);
  lum_new = max(lum_new, lum * CP.shadow_floor);
  let ratio = lum_new / max(lum, 1e-4);
  var out = rgb * ratio;
  let mx = max(out.r, max(out.g, out.b));
  if (mx > CP.ceil && ratio > 1.0) {
    let scale = CP.ceil / max(mx, 1e-6);
    out = out * scale;
  }
  let q = vec3<u32>(floor(clamp(out * 255.0 + 0.5, vec3<f32>(0.0), vec3<f32>(255.0))));
  c_dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""

# ---------------------------------------------------------------- 人像蒙版（autograde._skin_mask）
# 零模型、确定性显示域 YCbCr 阈值蒙版，与 CPU `_skin_mask` 逐式对齐：
#   y = 0.299r+0.587g+0.114b, cb = 0.564(b-y)+0.5, cr = 0.713(r-y)+0.5
#   m = band(y,0.22,0.90,0.06) * band(cr,0.54,0.72,0.04) * band(cb,0.38,0.55,0.04)
# 顺带用原子计数统计 `m > 0.05` 的像素数（覆盖率早退：< 0.2% 视为无肤色，不做后续模糊）。
WGSL_PORTRAIT_MASK = """
struct PtMaskP { w: u32, h: u32, pad0: u32, pad1: u32 };
@group(0) @binding(0) var<uniform> MP: PtMaskP;
@group(0) @binding(1) var<storage, read> m_src: array<u32>;
@group(0) @binding(2) var<storage, read_write> m_mask: array<f32>;
@group(0) @binding(3) var<storage, read_write> m_cnt: array<atomic<u32>>;

fn sstep_m(v: f32, a: f32, b: f32) -> f32 {
  let t = clamp((v - a) / max(b - a, 1e-6), 0.0, 1.0);
  return t * t * (3.0 - 2.0 * t);
}

fn band_m(v: f32, lo: f32, hi: f32, soft: f32) -> f32 {
  return sstep_m(v, lo, lo + soft) * (1.0 - sstep_m(v, hi - soft, hi));
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= MP.w || gid.y >= MP.h) { return; }
  let i = gid.y * MP.w + gid.x;
  let px = m_src[i];
  let r = f32(px & 255u) / 255.0;
  let g = f32((px >> 8u) & 255u) / 255.0;
  let b = f32((px >> 16u) & 255u) / 255.0;
  let y = 0.299 * r + 0.587 * g + 0.114 * b;
  let cb = 0.564 * (b - y) + 0.5;
  let cr = 0.713 * (r - y) + 0.5;
  let m = band_m(y, 0.22, 0.90, 0.06)
        * band_m(cr, 0.54, 0.72, 0.04)
        * band_m(cb, 0.38, 0.55, 0.04);
  m_mask[i] = m;
  if (m > 0.05) { atomicAdd(&m_cnt[0], 1u); }
}
"""

# ---------------------------------------------------------------- 人像肤色保护（autograde.protect_portrait）
# 仅在羽化蒙版 m > 0.01 的像素上做：Lab 域肤色向原图锚点回拉（色相 + 往黄 1.2°、彩度略收）
# + 中间调自然偏白 + headroom 色域收口 + 高光肩部；其余像素逐字节保持 graded 原值。
# 常量占位符 `__PT_*__` 由 `gpu/portrait_apply.py::_apply_wgsl()` 从 `autograde` 现役常量
# 注入（避免抄两份漂移；WGSL 满是花括号，不能用 str.format）。
WGSL_PORTRAIT_APPLY = LAB_WGSL_FUNCS + """
struct PtP {
  w: u32, h: u32, pad0: u32, pad1: u32,
  s: f32, pad2: f32, pad3: f32, pad4: f32,
};
@group(0) @binding(0) var<uniform> PP: PtP;
@group(0) @binding(1) var<storage, read> p_src: array<u32>;
@group(0) @binding(2) var<storage, read> p_grd: array<u32>;
@group(0) @binding(3) var<storage, read> p_mask: array<f32>;
@group(0) @binding(4) var<storage, read_write> p_dst: array<u32>;

fn sstep_p(v: f32, a: f32, b: f32) -> f32 {
  let t = clamp((v - a) / max(b - a, 1e-6), 0.0, 1.0);
  return t * t * (3.0 - 2.0 * t);
}

// Lab → 线性 sRGB（不裁剪，与 autograde._lab_to_linear 同式）
fn lab_to_lin_pt(l: f32, a: f32, b: f32) -> vec3<f32> {
  let fy = (l + 16.0) / 116.0;
  let fx = fy + a / 500.0;
  let fz = fy - b / 200.0;
  let X = finv1(fx) * 0.95047;
  let Y = finv1(fy);
  let Z = finv1(fz) * 1.08883;
  let r = 3.240454912185669 * X - 1.5371389389038086 * Y - 0.4985315799713135 * Z;
  let g = -0.969266414642334 * X + 1.8760108947753906 * Y + 0.041556086391210556 * Z;
  let bl = 0.055643416941165924 * X - 0.20402584969997406 * Y + 1.057225227355957 * Z;
  return vec3<f32>(r, g, bl);
}

fn in_gamut_pt(l: f32, a: f32, b: f32) -> bool {
  let lin = lab_to_lin_pt(l, a, b);
  let eps = __PT_GAMUT_EPS__;
  return lin.r >= -eps && lin.r <= 1.0 + eps
      && lin.g >= -eps && lin.g <= 1.0 + eps
      && lin.b >= -eps && lin.b <= 1.0 + eps;
}

// Lab → 浮点 sRGB（与 autograde._lab_to_rgb_f(clip_upper=True) 同式：线性值夹 [0,1]）
fn lab_to_rgb_f(l: f32, a: f32, b: f32) -> vec3<f32> {
  let lin = clamp(lab_to_lin_pt(l, a, b), vec3<f32>(0.0), vec3<f32>(1.0));
  let enc = 1.055 * pow(max(lin, vec3<f32>(1e-8)), vec3<f32>(0.4166666666666667)) - vec3<f32>(0.055);
  let srgb = select(enc, lin * 12.92, lin <= vec3<f32>(0.0031308));
  return clamp(srgb, vec3<f32>(0.0), vec3<f32>(1.6));
}

// 高光肩部（autograde._shoulder：knee 0.86 → target 0.97 的 smoothstep 软收口）
fn shoulder_p(x: f32) -> f32 {
  let knee = __PT_SHOULDER_KNEE__;
  let tgt = __PT_SHOULDER_TARGET__;
  let hi = clamp((x - knee) / max(1.0 - knee, 1e-4), 0.0, 1.0);
  let eased = hi * hi * (3.0 - 2.0 * hi);
  return select(x, knee + (tgt - knee) * eased, x > knee);
}

@compute @workgroup_size(8, 8, 1)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x >= PP.w || gid.y >= PP.h) { return; }
  let i = gid.y * PP.w + gid.x;
  let gp = p_grd[i];
  let m = p_mask[i];
  if (m <= 0.01) {
    p_dst[i] = gp;
    return;
  }
  let sp = p_src[i];
  let sl = rgb_u8_to_lab(f32(sp & 255u), f32((sp >> 8u) & 255u), f32((sp >> 16u) & 255u));
  let gl = rgb_u8_to_lab(f32(gp & 255u), f32((gp >> 8u) & 255u), f32((gp >> 16u) & 255u));
  let s = PP.s;
  let Cs = sqrt(sl.y * sl.y + sl.z * sl.z);
  let Cg = sqrt(gl.y * gl.y + gl.z * gl.z);
  let hs = degrees(atan2(sl.z, sl.y));
  let hg = degrees(atan2(gl.z, gl.y));

  let w = __PT_PROTECT__ * s;
  let c_target = Cs * (1.0 - __PT_FAIR_CHROMA__ * s);
  let c_new = Cg + (c_target - Cg) * w;
  let hue_w = sstep_p(Cs, 3.0, 10.0);
  let dh = (((hs + __PT_FAIR_HUE__ * s * hue_w - hg + 180.0) % 360.0) + 360.0) % 360.0 - 180.0;
  let h_new = hg + dh * w * hue_w;
  let hrad = h_new * 0.017453292519943295;
  var a_new = c_new * cos(hrad);
  var b_new = c_new * sin(hrad);

  let w_hi = 1.0 - sstep_p(gl.x, __PT_HL_FULL__, __PT_HL_SAFE__);
  let w_sh = sstep_p(gl.x, __PT_SH_LO__, __PT_SH_HI__);
  let L_new = clamp(gl.x + __PT_FAIR_L__ * s * w_hi * w_sh, 0.0, 98.0);

  // 色域收口：与 _chroma_headroom 同一套二分（只缩放 a/b，保持 L 与色相），
  // hr < 1 时再留 1.5% 余量，避免亮肤色贴边被硬裁。
  var lo = 0.0;
  var hi = __PT_LCH_CEIL__;
  for (var k: i32 = 0; k < __PT_LCH_ITERS__; k = k + 1) {
    let mid = (lo + hi) * 0.5;
    if (in_gamut_pt(L_new, a_new * mid, b_new * mid)) { lo = mid; } else { hi = mid; }
  }
  let hr = lo;
  if (hr < 1.0) {
    let sc = hr * 0.985;
    a_new = a_new * sc;
    b_new = b_new * sc;
  }

  let rgb = lab_to_rgb_f(L_new, a_new, b_new);
  let sh = vec3<f32>(shoulder_p(rgb.r), shoulder_p(rgb.g), shoulder_p(rgb.b));
  let grd_f = vec3<f32>(f32(gp & 255u), f32((gp >> 8u) & 255u), f32((gp >> 16u) & 255u));
  let blended = grd_f * (1.0 - m) + sh * 255.0 * m;
  let q = vec3<u32>(floor(clamp(blended + 0.5, vec3<f32>(0.0), vec3<f32>(255.0))));
  p_dst[i] = q.x | (q.y << 8u) | (q.z << 16u) | (255u << 24u);
}
"""
