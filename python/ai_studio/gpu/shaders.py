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
