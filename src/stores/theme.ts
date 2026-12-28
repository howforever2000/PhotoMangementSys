import { defineStore } from "pinia";
import { computed, ref, watch } from "vue";
import {
  componentTone,
  glassBandContrast,
  gradientAverage,
  hexToRgb,
  hexToRgba,
  applyTemperature,
  isDarkText,
  linkOnGlass,
  mixRgb,
  onBgText,
  relLum,
  rgbToHex,
  saturateColor,
  type Rgb,
} from "../utils/color";
/* FEAT-252：材质注册表 —— 材质行为（body 类 / 是否开滤镜 / 仪表墙映射）的唯一真源 */
import { getMaterial } from "../theme/materials.ts";
import { applyMaterialTo, materialBackdropCss } from "../theme/applyMaterial.ts";
import { DEFAULTS, isDefaultLook, normalizePrefs, type BackgroundStyle, type Material, type Prefs, type ThemeMode, type WidgetMaterial } from "../utils/prefs";
import { ALL_PRESETS, matchesPreset, presetPrefs, type Preset } from "../utils/presets";
/* FEAT-192：默认背景图 = 登录页那张启动封面（星空银河）。作为构建产物里的内置资源引用
   （Vite 会给出带哈希的 URL），**不写 localStorage** —— 否则 1MB 的 data URL
   必然撞上存储配额，进而把整套偏好保存都拖掉（本文件开头的键分离就是这么来的）。 */
import defaultWallpaper from "../../covers/login-starfield.jpg";

/** 偏好设置与背景图分开存储：
 *  - 背景图 data URL 可能几百 KB，若和偏好一起写，超出 localStorage 配额时会导致
 *    整个主题保存失败（表现为"下次登录设置就丢了"）。分开存，图片写失败也不影响偏好。 */
const KEY_PREFS = "pm-theme";
const KEY_IMAGE = "pm-theme-image";

/** 深色模式对应的默认纯色背景（setMode 在亮/暗之间同步底色时用） */
const DARK_BG = "#1a1428";

/** 浅色模式的默认渐变三色（纸白暖中性）。
 *  DEFAULTS 里只有深色档（因为默认外观是启动封面），
 *  这里补上浅色档，供 setMode 切模式时同步渐变用（FEAT-105）。
 *  取值与浅色预设「纸白暖中性」一致，避免"切模式后渐变和预设对不上"。 */
const LIGHT_GRAD: [string, string, string] = ["#faf8f5", "#f0ece6", "#ddd7cd"];

/** 默认背景图（启动封面）的构建产物 URL */
export const DEFAULT_WALLPAPER = defaultWallpaper;

/** 背景图遮罩的取色与四个端点（layerScrim 与「可读性读数」共用，避免两处漂移）。
 *  FEAT-192 换星空壁纸后整体调轻（旧值 0.52/0.34/0.26/0.38）：新壁纸本身极暗
 *  （全图中位相对亮度 0.017，旧落日图最亮处 0.55），旧口径会把银河压成一片纯深蓝。
 *  即便如此，最亮星团处白字仍有 8.7:1 以上，远高于 4.5:1 的 AA 门槛。 */
const SCRIM_RGB: Rgb = [10, 8, 20];
const SCRIM_STOPS = [0.34, 0.18, 0.12, 0.22];
/** 遮罩的等效不透明度（四端点均值）：把背景图折算成「等效色带」时用它 */
const SCRIM_MEAN_ALPHA = SCRIM_STOPS.reduce((a, b) => a + b, 0) / SCRIM_STOPS.length;

function loadPrefs(): Prefs {
  try {
    const raw = localStorage.getItem(KEY_PREFS);
    if (!raw) return { ...DEFAULTS };
    const parsed = JSON.parse(raw);
    // 旧版本把背景图 data URL 存在偏好里，容易超出配额导致保存失败：迁移到单独的 key
    if (parsed && typeof parsed === "object" && "bgImage" in parsed) {
      const old = parsed as Record<string, unknown>;
      const oldImg = old["bgImage"];
      delete old["bgImage"];
      if (typeof oldImg === "string" && oldImg.startsWith("data:image") && !localStorage.getItem(KEY_IMAGE)) {
        try {
          localStorage.setItem(KEY_IMAGE, oldImg);
        } catch {
          /* 图片过大则丢弃，不影响偏好 */
        }
      }
      const prefs = normalizePrefs(old);
      try {
        localStorage.setItem(KEY_PREFS, JSON.stringify(prefs));
      } catch {
        /* 忽略 */
      }
      return prefs;
    }
    // FEAT-086：旧结构（无 gradMid/compAlpha/material）在这里归一化补齐
    return normalizePrefs(parsed);
  } catch {
    return { ...DEFAULTS };
  }
}

function loadImage(): string {
  try {
    return localStorage.getItem(KEY_IMAGE) ?? "";
  } catch {
    return "";
  }
}

/* 背景亮度/对比度与组件色调派生的纯函数已抽到 utils/color.ts（FEAT-084）：
   同一套 RGB/WCAG 工具供背景对比与组件色调共用，且可被 node:test 直接单测。 */

/**
 * 全局主题/皮肤状态。
 * 登录页固定使用设计封面；主页与其余页面共用这里的背景（纯色 / 渐变 / 背景图+透明度），
 * 并可与浅色/深色模式自由搭配。所有设置持久化到 localStorage，重启应用后仍生效。
 */
export const useThemeStore = defineStore("theme", () => {
  const saved = loadPrefs();
  /* 基础色调入口已移除 + 整体转暗（Q4-A）：模式固定为默认值。
     否则旧 localStorage 里的 light 会让新视觉世界对老安装不生效。 */
  const mode = ref<ThemeMode>(DEFAULTS.mode);
  // 归一化：保证始终是合法小写 hex / 合法数值（坏值回落默认，FEAT-086 走 normalizePrefs）
  const compColor = ref(saved.compColor);
  /** FEAT-086：组件玻璃不透明度（容器基准；面板/弹层按固定偏移派生） */
  const compAlpha = ref(saved.compAlpha);
  /** FEAT-087：全局饱和度缩放（1 = 原始色）——统一风格的总闸门 */
  const saturation = ref(saved.saturation);
  /* Q3 色温：**模块已停用**（色相调节交给调色盘，滑块功能重叠且只能走单一暖冷轴）。
     连同 applyTemperature 的九个接入点一起保留，只把值钉死为 0。

     为什么不能连字段一起删：老安装的 localStorage 里可能已写入 temperature，
     若从 Prefs 结构里拿掉它，normalizePrefs 会把整套偏好打回默认
     （背景图、预设选择全丢，且不可逆）。字段留着、值恒 0 ⇒ 外观逐像素不变。

     为什么保留管线：将来若要把色温做成调色盘预设（如「暖光/冷光/中性」三档），
     只需改 temp() 的入参，其余接入点无需改动。applyTemperature 在 t=0 时严格
     返回原色（color.test.ts 已对全站在用的每个色值断言过），所以停用状态
     零开销、零视觉变化。 */
  /** FEAT-086：卡片材质（普通/液态），预设一律普通卡片 */
  const material = ref<Material>(saved.material);
  /* FEAT-117：材质**只有一个维度**了。
     FEAT-110 曾给仪表墙单独开了一个 widgetMaterial（glass/plain），
     理由是"仪表墙是另一个语境"。实际使用中用户点了两次都以为坏了一个：
     两套开关名字都叫"液态玻璃 / 普通"，改一个另一个不动，没人能记住哪套管哪儿。
     材质是"这个界面是什么做的"，不该按页面分叉。
     这里保留 widgetMaterial 这个名字（外面 UiWidget 仍在读），
     但它**降级为 material 的派生值**，不再持久化、不再能被单独设置。
     映射：liquid → glass，plain → plain。旧 prefs 里的 widgetMaterial
     仍然被 normalizePrefs 读取（不报错），只是不再生效。 */
  const widgetMaterial = computed<WidgetMaterial>(() => getMaterial(material.value).widget);
  const bgStyle = ref<BackgroundStyle>(saved.bgStyle);
  const bgColor = ref(saved.bgColor);
  const gradFrom = ref(saved.gradFrom);
  /** FEAT-086：三段渐变中段色标 */
  const gradMid = ref(saved.gradMid);
  const gradTo = ref(saved.gradTo);
  const gradAngle = ref(saved.gradAngle);
  const bgOpacity = ref(saved.bgOpacity);
  const bgImage = ref(loadImage());

  /* 生效的背景图：用户自定义图优先，否则回落到内置的启动封面。
     必须声明在前（放在后面会被 layerImage / watch 的 immediate 提前引用 → TDZ，
     FEAT-086 的 containerAlpha 踩过同一个坑）。 */
  const bgImageEff = computed(() => bgImage.value || DEFAULT_WALLPAPER);
  /** 是否在用内置封面（决定主题弹窗默认卡的高亮状态）——第二个参数是「用户有没有自定义图」 */
  const isStartupCover = computed(() => isDefaultLook(prefsSnapshot(), !!bgImage.value));

  /** 当前偏好的纯对象快照（persist 与「是否默认外观」共用一个来源，避免两处字段清单漂移） */
  function prefsSnapshot(): Prefs {
    return {
      mode: mode.value,
      compColor: compColor.value,
      compAlpha: compAlpha.value,
      saturation: saturation.value,
      temperature: 0, /* 色温模块停用：永远写 0，旧值不再被读回（见上方说明） */
      material: material.value,
      bgStyle: bgStyle.value,
      bgColor: bgColor.value,
      gradFrom: gradFrom.value,
      gradMid: gradMid.value,
      gradTo: gradTo.value,
      gradAngle: gradAngle.value,
      bgOpacity: bgOpacity.value,
    };
  }

  function persist() {
    try {
      localStorage.setItem(KEY_PREFS, JSON.stringify(prefsSnapshot()));
    } catch {
      /* 忽略 */
    }
  }

  /** FEAT-086：一键套用预定义效果（整套联动：三段渐变 + 组件色 + 透明度 + 深浅模式）
   *
   *  2026-12 交互修正：**不再覆盖材质**。
   *  材质是"这个界面是什么做的"（普通卡片 / 液态 / 磨砂），与"配色是哪一套"是两条
   *  独立的轴；主题弹窗里也一直把材质放在「自定义效果」而不是预定义页。
   *  旧行为是每次点预设都把材质重置成普通卡片 —— 用户先选好液态玻璃、再点一套配色，
   *  材质就悄悄没了，只能回去重选。预设仍然携带 material 字段（presets.test 依赖它），
   *  只是应用时不再下发。
   */
  function applyPreset(p: Preset) {
    const patch = presetPrefs(p);
    bgStyle.value = patch.bgStyle!;
    gradFrom.value = patch.gradFrom!;
    gradMid.value = patch.gradMid!;
    gradTo.value = patch.gradTo!;
    gradAngle.value = patch.gradAngle!;
    compColor.value = patch.compColor!;
    compAlpha.value = patch.compAlpha!;
    /* FEAT-103：预设现在自带深浅模式（深浅配对）。
       必须走 setMode 而不是直接 mode.value = ...，因为 setMode 还负责
       "把纯色背景从另一模式的默认值同步过去"（避免深色模式 + 浅色纯底色
       这种不可读组合）。直接赋值会让用户切到浅色预设后，如果之前用的是
       纯色背景，仍停在深色底上。
       顺序：先设定预设色值（上面），再切模式 —— 切模式时 bgColor 的判断
       不依赖 gradFrom/gradTo（它只管纯色），两者不冲突。 */
    if (patch.mode && patch.mode !== mode.value) {
      setMode(patch.mode);
    }
    persist();
  }

  /** 单独保存背景图（压缩后的 data URL），失败不影响其他偏好 */
  function saveImage(data: string) {
    bgImage.value = data;
    try {
      if (data) localStorage.setItem(KEY_IMAGE, data);
      else localStorage.removeItem(KEY_IMAGE);
    } catch {
      /* 图片过大等：保留内存中的值，仅不持久化 */
    }
  }

  /** 切换亮暗模式：若纯色背景仍是另一模式的默认值（用户未自定义），则同步换成对应色调，
   *  避免「深色模式 + 浅色背景」这种不可读组合。
   *
   *  FEAT-105 修：原来只管了**纯色底**（bgColor），漏了**渐变底**三色标。
   *  于是出现这个错配态：用户在浅色预设（纸白 #faf8f5/#f0ece6/#ddd7cd）下点「深色」，
   *  mode 变成 dark → body 挂 theme-dark → tokens.css 的 --c-* 切到深色档（白字），
   *  而页面底仍是浅色渐变 —— 白字落在浅底上，1.03:1，完全看不见。
   *  （这正是用户截图里"浅色背景 + 白色文字"的成因。）
   *
   *  现在：渐变三色若还是本模式的默认值（用户没手动调过），一并换成目标模式的默认渐变。
   *  用户手动改过渐变则**不动** —— 那是他明确选的配色，不该被模式切换覆盖。
   */
  function setMode(next: ThemeMode) {
    const pairDefault = next === "dark" ? DEFAULTS.bgColor : DARK_BG;
    if (bgColor.value === pairDefault || bgColor.value === DEFAULTS.bgColor || bgColor.value === DARK_BG) {
      bgColor.value = next === "dark" ? DARK_BG : DEFAULTS.bgColor;
    }
    /* 渐变三色：仅当还是**当前模式**的默认值时跟随切换。
       判据用“当前模式默认值”或“目标模式默认值”两种 —— 覆盖“从预设切到模式”
       与“从模式切到预设”两条路径。 */
    const darkGrad = [DEFAULTS.gradFrom!, DEFAULTS.gradMid!, DEFAULTS.gradTo!];
    const lightGrad = LIGHT_GRAD;
    const cur = isDark.value ? darkGrad : lightGrad;
    const target = next === "dark" ? darkGrad : lightGrad;
    const isDefaultGrad =
      gradFrom.value === cur[0] || gradFrom.value === target[0] || gradFrom.value === DEFAULTS.gradFrom!;
    if (isDefaultGrad && bgStyle.value === "gradient") {
      gradFrom.value = target[0];
      gradMid.value = target[1];
      gradTo.value = target[2];
    }
    mode.value = next;
    persist();
  }

  function reset() {
    mode.value = DEFAULTS.mode;
    compColor.value = DEFAULTS.compColor;
    compAlpha.value = DEFAULTS.compAlpha;
    saturation.value = DEFAULTS.saturation;
    material.value = DEFAULTS.material;
    bgStyle.value = DEFAULTS.bgStyle;
    bgColor.value = DEFAULTS.bgColor;
    gradFrom.value = DEFAULTS.gradFrom;
    gradMid.value = DEFAULTS.gradMid;
    gradTo.value = DEFAULTS.gradTo;
    gradAngle.value = DEFAULTS.gradAngle;
    bgOpacity.value = DEFAULTS.bgOpacity;
    saveImage("");
    persist();
  }

  /* ---------- FEAT-087：全局饱和度统一管线 ----------
     用户选定的**基础色**（组件色调 / 背景纯色 / 渐变三色标）：
     所有下游派生（玻璃等效底、文字对比、图层 CSS）一律读这两个访问器，
     因此饱和度一处生效、对比度也跟着重算（saturateColor 只改 S 不改 L，
     文字对比不会被饱和度调整弄崩）。
     品牌色/语义色族另在 applyAccentVars 里下发（含组件里已注册的 var 引用）。 */
  const sat = (hex: string) => saturateColor(hex, saturation.value);

  /* ---------- Q3：色温管线（已停用，见下） ----------
     色温滑块已按用户决定移除（色相调节交给调色盘，滑块功能重叠且只能走单一轴）。
     但**管线本身刻意保留**，只把值钉死为 0：

     为什么不能连字段一起删：老安装的 localStorage 里可能已写入 temperature，
     若从 Prefs 结构里拿掉它，normalizePrefs 会把整套偏好打回默认
     （背景图、预设选择全丢，且不可逆）。字段留着、值恒 0 ⇒ 外观逐像素不变。

     为什么保留 applyTemperature 的调用点：将来若要把色温做成调色盘预设
     （比如「暖光/冷光/中性」三档），只需改这一行的入参，其余九个接入点无需改动。
     applyTemperature 在 temperature=0 时严格返回原色（color.test.ts 已断言），
     所以停用状态零开销、零视觉变化。 */
  const temp = (hex: string) => applyTemperature(sat(hex), DEFAULTS.temperature);
  /* 经色温后的四个背景/组件入口。中间层不再是 compColorEff 这类「只过饱和度」的
     访问器 —— 保留它们会让两条管线并存、下游随时可能取错一条（那正是本次要消除的）。 */
  const compColorTemp = computed(() => temp(compColor.value));
  const bgColorTemp = computed(() => temp(bgColor.value));
  const gradFromTemp = computed(() => temp(gradFrom.value));
  const gradMidTemp = computed(() => temp(gradMid.value));
  const gradToTemp = computed(() => temp(gradTo.value));

  /* ---------- 背景层样式（App.vue 全局背景，作用于除登录页外的所有页面） ---------- */

  /** 底层：纯色或三段渐变；背景图模式下作为图片底色 */
  const layerBase = computed(() => {
    if (bgStyle.value === "gradient") {
      // FEAT-086：三段色标（旧数据无中段时 normalizePrefs 已补出中点，兼容两段视觉）
      return {
        background: `linear-gradient(${gradAngle.value}deg, ${gradFromTemp.value}, ${gradMidTemp.value}, ${gradToTemp.value})`,
      };
    }
    return { background: bgColorTemp.value };
  });

  /** 图片层：仅背景图模式有值，透明度只淡化图片不影响文字 */
  const layerImage = computed(() => {
    if (bgStyle.value !== "image") return null;
    return {
      backgroundImage: `url(${bgImageEff.value})`,
      backgroundSize: "cover",
      backgroundPosition: "center",
      opacity: bgOpacity.value,
    };
  });

  /**
   * 背景图上的遮罩（FEAT-094）。
   * 页面级文字（页头标题、面包屑、返回/主页按钮、相册统计）是直掽压在背景上的，
   * 而壁纸的局部亮度差很大（落日图：底部深靖山 0.05 → 天空亮带 0.55，相差 10 倍），
   * 主题只能给一个文字色 —— 实测白字在天空带上只有 3.3~4.1:1（不够 4.5）。
   * 所以补一层**上重下轻**的遮罩：页头永远在最上方 → 上端压得较重；
   * 中部留给卡片（卡片自带玻璃底），底部轻收以免画面发死。
   * 这里不用渐变背景那种「按均值算对比」的自适应 —— 局部亮块靠遮罩硬压，
   * 与登录页（.auth-overlay）同一思路。
   */
  const layerScrim = computed(() => {
    if (bgStyle.value !== "image") return null;
    const [a0, a1, a2, a3] = SCRIM_STOPS;
    const c = rgbToHex(SCRIM_RGB);
    return {
      backgroundImage:
        `linear-gradient(180deg, ${hexToRgba(c, a0)} 0%, ${hexToRgba(c, a1)} 34%, ` +
        `${hexToRgba(c, a2)} 66%, ${hexToRgba(c, a3)} 100%)`,
    };
  });

  /* ---------- 文字配色：两层模型（BUG-2026-0919-002 / BUG-2026-0919-004） ----------
   * 教训：v1 曾把 --color-text 整体改成「与页面背景对比」，但绝大多数文字实际
   * 落在卡片上（卡片底色由模式决定）——深色模式 + 浅色页面背景时卡片文字被
   * 翻成深色，反而看不清（用户截图回归）。
   * 正确模型：
   *   - textColor / subTextColor：跟随浅/深模式 → 用于卡片/面板等**自有底色**区域；
   *   - onBgColor / onBgSubColor：与**实际页面背景**（纯色/渐变/背景图均色×透明度）
   *     做对比度计算 → 仅用于直接落在页面背景上的标题/说明文字。
   * onBg 规则（按用户要求）：a.与所选模式的文字色尽量一致（对比 ≥4.5:1 原样用）；
   * b.不足 4.5:1 时在黑/白两端取对比更高的一端。 */

  const isDark = computed(() => mode.value === "dark");

  /** 背景图平均色（异步采样；null=尚未算出，先按底层纯色处理） */
  const bgImageAvg = ref<[number, number, number] | null>(null);
  /* 背景图的「暗 / 中 / 亮」三条分位色带（FEAT-094）：界面要如实告诉你
     「当前组件透明度下最差的那条带还剩多少对比」——只看均值会掩盖局部亮块的危害。 */
  const bgImageBands = ref<Rgb[] | null>(null);
  function sampleBgImage(dataUrl: string) {
    if (!dataUrl || typeof document === "undefined") {
      bgImageAvg.value = null;
      bgImageBands.value = null;
      return;
    }
    const img = new Image();
    img.onload = () => {
      try {
        const N = 32;
        const cv = document.createElement("canvas");
        cv.width = N;
        cv.height = N;
        const ctx = cv.getContext("2d", { willReadFrequently: true })!;
        ctx.drawImage(img, 0, 0, N, N);
        const d = ctx.getImageData(0, 0, N, N).data;
        let r = 0, g = 0, b = 0;
        const px = d.length / 4;
        const colors: Rgb[] = [];
        for (let i = 0; i < d.length; i += 4) {
          r += d[i];
          g += d[i + 1];
          b += d[i + 2];
          colors.push([d[i], d[i + 1], d[i + 2]]);
        }
        bgImageAvg.value = [Math.round(r / px), Math.round(g / px), Math.round(b / px)];
        // 分位采样：P05 / P50 / P95 三条带，抗单像素噪声
        colors.sort((a, c) => relLum(a) - relLum(c));
        const at = (t: number) => colors[Math.min(colors.length - 1, Math.floor(t * colors.length))];
        bgImageBands.value = [at(0.05), at(0.5), at(0.95)];
      } catch {
        bgImageAvg.value = null;
        bgImageBands.value = null;
      }
    };
    img.onerror = () => {
      bgImageAvg.value = null;
      bgImageBands.value = null;
    };
    img.src = dataUrl;
  }
  watch(bgImageEff, sampleBgImage, { immediate: true });

  /** 实际背景的 RGB（图层叠加后的等效色；三段渐变取分段积分均值） */
  const effectiveBg = computed<[number, number, number]>(() => {
    const base = hexToRgb(bgColorTemp.value);
    if (bgStyle.value === "gradient") {
      return gradientAverage(
        hexToRgb(gradFromTemp.value),
        hexToRgb(gradMidTemp.value),
        hexToRgb(gradToTemp.value),
      );
    }
    if (bgStyle.value === "image") {
      // 图片层以 bgOpacity 叠在底层纯色之上：等效色 = 图片均色*α + 底色*(1-α)
      const avg = bgImageAvg.value;
      if (!avg) return base;
      return mixRgb(avg, base, 1 - bgOpacity.value);
    }
    return base;
  });

  /**
   * 页面底是浅色还是深色 —— **按实际背景明度判，不按 mode 判**。
   *
   * tokens.css §3 已经为 --c-* 踩过一次这个坑（「深色模式 + 浅色预设」→ 白底白字）。
   * 材质的白玻璃/暗壁同理：浅底上再画白玻璃 = 没有板。
   */
  const onLightBg = computed(() => relLum(effectiveBg.value) >= 0.5);

  /**
   * 液态填充色的**色相** —— 深浅底走两个相反方向（FEAT-121）。
   *
   * 深底：向白提亮 12%（湿玻璃，保留 M3 的结论：掺白 20% 会变成「上漆的板」）。
   * 浅底：向冷灰压暗 **20%**。这是本轮的核心修复 ——
   *   「白玻璃」落在白纸上等于没有板。实测（.visual/probe-liquid2.mjs，晨雾青瓷底
   *   #ecf3f0）：旧填充 rgba(240,245,243,.68) 与背景明度差 < 2%，于是高光、棱环、
   *   模糊全都「画了但看不见」，整块卡读起来就是一张白卡。
   *   12% 还不够：实测只拉开 6~8% 明度差，且 25% 与 72% 两个 alpha 在屏幕上只差
   *   2~3 个色阶（滑块“没反应”的第二个原因）。20% 之后板面稳定比背景低一档。
   *
   * 注：只改**色相**，不改 alpha —— alpha 的唯一来源是滑块（见 effectiveAlpha）。
   */
  const fillColor = computed(() => {
    /* 只有「开了 backdrop-filter 的材质」才做色相位移（FEAT-252：由注册表判定，
       不再写死 === "liquid"）—— 实心卡片没有模糊层，压暗/提亮只会让它脏。 */
    if (!getMaterial(material.value).backdrop) return compColorTemp.value;
    const base = hexToRgb(compColorTemp.value);
    return rgbToHex(
      onLightBg.value
        ? mixRgb(base, [38, 52, 48], 0.2)
        : mixRgb(base, [255, 255, 255], 0.12),
    );
  });

  /**
   * FEAT-121：液态透明度 = **滑块原值**。
   *
   * 旧实现（FEAT-103）给液态加了「−0.04 → 下限 0.58 → 对比度安全阀」，结果是
   * 滑块 0~62% 全被夹成同一个数：实测 compAlpha 0.2 / 0.5 都下发 0.58，
   * 只有 >0.62 才开始动 —— 用户拖了半天画面不变，这不是错觉，是夹死的。
   *
   * 那套夹法的前提是「玻璃只用在浮层上，填充不够实就看不清字」；现在材质是
   * 用户可选的卡面，通透明度本身就是他要调的那个观感，工具不该偷偷改他的值。
   *
   * 可读性怎么保：文字色本来就按 glassRgb（玻璃等效底色）现算，alpha 一降，
   * 等效底色自动贴近背景、文字取向跟着翻；主题弹窗里那条
   * 「实测最深色带 ≈ x:1」会如实报警 —— 交给读数，不替用户做决定。
   */
  const effectiveAlpha = computed(() => compAlpha.value);

  /** 玻璃等效底色：组件色调以 **有效 alpha**（滑块 + 材质偏移）叠在**实际页面背景**上。
   *  文字对比必须对着这个等效色算——玻璃是半透明的，只拿色调原色判断会误判
   *  （深墨绿玻璃叠在白背景上其实是中灰，该配深色字而不是浅色字）。
   *  fillColor 参与：液态掺白后等效底色变浅，文字取向必须跟着变。 */
  const glassRgb = computed(() =>
    mixRgb(effectiveBg.value, hexToRgb(fillColor.value), effectiveAlpha.value),
  );
  const glassTone = computed(() => componentTone(rgbToHex(glassRgb.value)));

  /** 容器/面板内文字：随玻璃等效底色自动取深/浅，保证 ≥4.5:1（方案 §四.4） */
  const textColor = computed(() => (glassTone.value.onDark ? "#f5f7ff" : "#1f2733"));
  const subTextColor = computed(() =>
    glassTone.value.onDark ? "rgba(228,235,255,.92)" : "rgba(36,48,68,.9)",
  );

  /** 页面背景上的文字：与实际背景做对比度计算
   *  （a 尽量一致 / b 不足 4.5 取更高 / c 双双不足黑白兜底 —— FEAT-086 预设中调背景可达 4.26:1） */
  const onBgColor = computed(() => onBgText(effectiveBg.value, isDark.value));
  const onBgSubColor = computed(() => {
    const [r, g, b] = hexToRgb(onBgColor.value);
    return `rgba(${r},${g},${b},.8)`;
  });
  /** 页面背景上文字的明暗方向：浅背景→深字（true）。供各页 msVars/tsVars 等
   *  页面级变量二分面板底/边框/悬停色的取向（旧写法按 mode.isDark 二分，
   *  在浅色预设 + 恒定 dark mode 下永远下发白字，是「文字融进浅背景」的根因） */
  const onBgDark = computed(() => isDarkText(onBgColor.value));

  /* 把「页面背景文字色」写到 body 内联 CSS 变量，供各页头部 title/subtitle 消费；
     --color-text* 不再内联覆盖——恢复由 main.css 的模式类控制（卡片语境）。 */
  function applyTextVars() {
    if (typeof document === "undefined") return;
    const body = document.body;
    body.style.setProperty("--color-on-bg", onBgColor.value);
    body.style.setProperty("--color-on-bg-2", onBgSubColor.value);
    /* FEAT-105：--c-* 改为跟随**实际页面背景**下发，而不是靠 body.theme-dark 类选。
       原来的做法（tokens.css 里 :root 深色 + body:not(.theme-dark) 浅色）假设
       "模式 == 背景明度"，这个假设在「深色模式 + 浅色预设」这类错配下不成立，
       结果就是浅色底上出现白字（用户截图：1.03:1）。
       这里按**实际背景的明度**决定 fg 档位，错配状态自然消失；
       body 类只留给 main.css 的 --color-* 家族使用。

       ⚠️ 判据用 effectiveBg（背景本身）的明度，**不是** isDarkText(onBgColor) ——
          后者判断的是「文字色深浅」，而这里要判断的是「背景深浅」，语义相反
          （浅底 + 深字 时它会返回 true，害我把白字发给浅底）。 */
    const bgLum = relLum(effectiveBg.value);
    const cOnDark = bgLum < 0.5; // 背景是深的 → 用浅色文字
    body.style.setProperty("--c-fg", cOnDark ? "#f2f0f4" : "#17161a");
    /* FEAT-105：墙板玻璃把底**提亮**了（白玻璃叠在深底上，板底从 #271d37
       变成 rgb(76,68,89)）。所以玻璃板上的次级文字需要比页面上的更亮：
       .58 白在那个底上只有 3.94:1（低于 AA）。
       这里给玻璃板单独一档更亮的次级色 —— 不是全局改 --c-fg-2，
       因为页面上的次级文字（不在玻璃上）不需要那么亮。 */
    body.style.setProperty("--c-fg-2", cOnDark ? "rgba(242,240,244,.68)" : "rgba(23,22,26,.66)");
    body.style.setProperty("--c-fg-3", cOnDark ? "rgba(242,240,244,.56)" : "rgba(23,22,26,.52)");
    body.style.setProperty("--c-rule", cOnDark ? "rgba(255,255,255,.075)" : "rgba(23,22,26,.085)");
    body.style.setProperty("--c-accent", cOnDark ? "#d4a24a" : "#7d571a");
    /* FEAT-105：玻璃板专用强调色。
       玻璃板把底**提亮**了（深色预设：#271d37 → rgb(76,68,89)），
       原本的 #d4a24a 金在那个底上只有 3.97:1。
       深色底上要**提亮**金色，浅色底上要**压暗**金色 —— 方向相反，
       所以不能写成固定值，得按底色明度分两档下发。 */
    body.style.setProperty("--c-accent-bright", cOnDark ? "#f0bd6a" : "#6b4a12");
    body.style.setProperty("--c-danger", cOnDark ? "#d96a6a" : "#b4453f");

    /* FEAT-107：无容器阅读层（--fg / --fg-2 / --fg-3 / --rule / --hover / --ctrl-line）
       这组值是给**直接压在壁纸上的文字**用的（数据带 / 左栏 / 图注 / 组头），
       与 --c-* 并行存在而不是替代它 —— --c-* 是按“承载面等效底色”标定的，
       承载面被删掉后那套值的标定基准就不成立了。

       为什么在这里下发而不是写在 tokens.css 的 :root / body:not(.theme-dark)：
         tokens.css 的两档靠 body 类选，而 body 类只能表达“用户选了哪个模式”；
         真正决定文字的应该是**背景的实际明度**（深色模式 + 浅色预设会错配）。
         这里跟 --c-* 用同一个 cOnDark 判据，两套值永远同向。 */
    body.style.setProperty("--fg", cOnDark ? "#f0eef3" : "#16151a");
    body.style.setProperty("--fg-2", cOnDark ? "rgba(240,238,243,.60)" : "rgba(22,21,26,.66)");
    /* --fg-3 要按「预设渐变最亮/最暗端」标定，不是纯黑/纯白底：
       深色 .38 → 最亮端 3.22:1（不达标）；浅色 .44 → 最暗端 2.83:1。
       提到 .52 / .60 后两边都 ≥4.5:1，且仍明显弱于 --fg-2。 */
    body.style.setProperty("--fg-3", cOnDark ? "rgba(240,238,243,.52)" : "rgba(22,21,26,.60)");
    body.style.setProperty("--rule", cOnDark ? "rgba(255,255,255,.085)" : "rgba(22,21,26,.10)");
    body.style.setProperty("--hover", cOnDark ? "rgba(255,255,255,.055)" : "rgba(22,21,26,.05)");
    body.style.setProperty(
      "--ctrl-line",
      cOnDark ? "rgba(255,255,255,.115)" : "rgba(22,21,26,.14)",
    );
    // 背景上的链接色：body.theme-dark 的 --color-link 恒为浅金（玻璃卡语境），
    // 落在页面背景上的链接需要另一套 —— 浅背景→深金，深背景→浅金
    body.style.setProperty("--color-link-on-bg", sat(onBgDark.value ? "#8a5a12" : "#ffd9a0"));
    // 背景图模式加一层与文字同向的细描边阴影，抵抗图片亮斑（星空亮部等）
    const onImage = bgStyle.value === "image" && !!bgImageEff.value;
    body.classList.toggle("theme-on-image", onImage);
    body.style.setProperty(
      "--pm-text-shadow",
      isDarkText(onBgColor.value)
        ? "0 1px 3px rgba(255,255,255,.28)"
        : "0 1px 3px rgba(0,0,0,.38)",
    );
  }
  /* watch 依赖：onBgColor 已含实际背景信息（含 compColor/compAlpha 的影响），
     再加上 mode —— 切模式时即便背景没变，fg 档位也要跟着重算。 */
  watch([onBgColor, onBgDark, bgStyle, bgImageEff, mode], applyTextVars, { immediate: true });

  /* ---------- 把深/浅色模式同步到 body ----------
     这样 main.css 中的 `body.theme-dark { --color-text: ... }` 才能覆盖全局，
     让 `color: inherit` 的元素也跟随主题（修复此前深色模式全局文字隐身的 Bug）。*/
  function applyBodyTheme(dark: boolean) {
    if (typeof document === "undefined") return;
    document.body.classList.toggle("theme-dark", dark);
  }
  // 初始化同步一次（覆盖刷新场景）
  applyBodyTheme(mode.value === "dark");
  watch(mode, (m) => applyBodyTheme(m === "dark"));

  /* ---------- 卡片材质切换（FEAT-086 / FEAT-100 / FEAT-252）----------
     材质是**注册表驱动**的：body 挂哪个类、清哪些旧类，全由 theme/materials.ts 决定，
     这里不再出现任何材质名面量 —— 加材质不需要改本文件。
     同时写 body[data-material]，供新 CSS / 调试探针使用。
     卡片（cardStyle 内联）与 .glass-surface / .m-glass（类）两条消费路径同时生效。 */
  function applyMaterial(m: Material) {
    if (typeof document === "undefined") return;
    applyMaterialTo(document.body, m);
  }
  applyMaterial(material.value);
  watch(material, applyMaterial);

  /* ---------- FEAT-110：widget 强调色（预设可覆盖） ----------
     默认落日金；松绿混色等预设自带 accent/accent2 时，命中该预设就下发。
     只写 --w-accent* 两个令牌，不动 --c-accent / --color-primary。
     判据用与 ThemeDialog 同一个 matchesPreset，保证“弹窗里高亮哪套，
     widget 就用哪套的强调色”，不会出现两处不一致。 */
  const activePreset = computed<Preset | null>(() => {
    const hit = ALL_PRESETS.find((p) =>
      matchesPreset(p, {
        bgStyle: bgStyle.value,
        gradFrom: gradFrom.value,
        gradMid: gradMid.value,
        gradTo: gradTo.value,
        compColor: compColor.value,
        compAlpha: compAlpha.value,
      }),
    );
    return hit ?? null;
  });

  /** 概览页专用：命中预设的三团有色光晕（无则 null，不渲染该层） */
  const widgetWash = computed<Record<string, string> | null>(() => {
    const w = activePreset.value?.washes;
    if (!w) return null;
    return {
      backgroundImage: [
        `radial-gradient(60% 46% at 12% -8%, ${w[0]}, transparent 62%)`,
        `radial-gradient(52% 40% at 94% 2%, ${w[1]}, transparent 66%)`,
        `radial-gradient(48% 38% at 80% 112%, ${w[2]}, transparent 62%)`,
      ].join(","),
    };
  });

  function applyWidgetAccent() {
    if (typeof document === "undefined") return;
    const p = activePreset.value;
    const set = (name: string, v?: string) => {
      if (v) document.body.style.setProperty(name, v);
      else document.body.style.removeProperty(name);
    };
    /* 不命中彩色预设时移除 inline 值 → 回落到 widget.css 的 :root/浅色档默认 */
    set("--w-accent", p?.accent);
    set("--w-accent-2", p?.accent2);
  }
  watch([bgStyle, gradFrom, gradMid, gradTo, compColor, compAlpha], applyWidgetAccent,
    { immediate: true });

  /* ---------- 组件色调下发（FEAT-084/085/086）：容器 = 玻璃 ----------
     玻璃底色 = 组件色调以 effectiveAlpha（滑块 + 材质偏移）叠在页面背景上（Q2-A），
     文字色对**玻璃等效底色**取对比更高的一侧；所有值常驻下发，
     换背景色/背景图/组件色调/透明度/材质都会重新推导。 */

  /** 玻璃分层透明度（由滑块 compAlpha + 材质偏移派生）：
   *  容器 = effectiveAlpha（滑块原值）/ 次级面板 +0.24 / 弹层 +0.36，封顶 0.95。
   *  必须声明在 applyCompColor 的 immediate watch 之前（TDZ：否则首帧就抛
   *  Cannot access 'containerAlpha' before initialization —— 冒烟实测踩过）。
   *
   *  FEAT-121：滑块不再被夹（见 effectiveAlpha），但**派生层仍保留一层底**：
   *  弹窗后面往往是照片，不是壁纸渐变 —— alpha 拖到 0 时卡片可以真的透明，
   *  而弹窗/菜单变成 36% 填充的话，黑底照片上的字会直接压不住。
   *  所以下限只加在弹层上（.55），卡面仍完全跟手 —— "拖滑块有变化"与
   *  "弹窗永远能读"这两件事不矛盾。 */
  const containerAlpha = computed(() => effectiveAlpha.value);
  const panelAlpha = computed(() => Math.min(0.95, effectiveAlpha.value + 0.24));
  const dialogAlpha = computed(() => Math.min(0.95, Math.max(0.55, effectiveAlpha.value + 0.36)));

  function applyCompColor() {
    if (typeof document === "undefined") return;
    const body = document.body;
    const tone = glassTone.value;
    body.style.setProperty("--color-surface", compFill(containerAlpha.value));
    body.style.setProperty("--color-surface-2", compFill(panelAlpha.value));
    body.style.setProperty("--color-border", tone.border);
    body.style.setProperty("--color-text", tone.text);
    body.style.setProperty("--color-text-2", tone.text2);
    body.style.setProperty("--color-text-3", tone.text3);
    /* 别名令牌必须在同一层下发：`--glass-bg: var(--color-surface)` 写在 :root 时，
       会用 :root 的值（白）在 :root 就算完，子元素继承到的是已解析的白底 */
    body.style.setProperty("--glass-bg", compFill(containerAlpha.value));
    body.style.setProperty("--liquid-bg", compFill(panelAlpha.value));
    body.style.setProperty("--glass-border", tone.border);
    /* 弹层档统一令牌（材质统一修复）：老 main.css 的 body.theme-dark .dialog
       把弹窗底写死成 rgba(30,34,46,.96)，弹窗从不跟随组件色/透明度/材质。
       现在按统一管线的弹层档（dialogAlpha = compAlpha + 0.36，下限 0.55）下发；
       compAlpha 默认 0.64 时该值为 0.95，与旧硬编码逐像素可比。 */
    body.style.setProperty("--dialog-bg", compFill(dialogAlpha.value));
    /* ---------- 原生下拉展开层（BUG-2026-1119-001） ----------
       <option> 的弹出列表是**浏览器原生窗口**，不吃 CSS 背景（除了 option 的
       background-color），也不吃 backdrop-filter。所以要给它一对**不透明**的
       底色/字色 —— 不能用 --color-surface*（带 alpha，按组件透明度下发）。

       字色取 tone.text（对玻璃等效底色算过对比度），底色取该文字的**反向**实色：
       深底（onDark）→ 深实底 + 浅字；浅底 → 白实底 + 深字。两者永远同向，
       不会出现「白底白字」这种底色与字色都偏亮的组合。 */
    body.style.setProperty("--popup-bg", tone.onDark ? "#1e222e" : "#ffffff");
    body.style.setProperty("--popup-fg", tone.text);
    /* 同时告诉 UA「这个控件该按深色/浅色绘制」：select 的弹层、滚动条、焦点环
       都吃这个值。用 dark 档的字面色而非 mode —— 浅色预设 + 深色模式这种错配下，
       popup 应该跟**实际底色**走，而不是跟用户选的模式开关走。 */
    body.style.setProperty("--popup-scheme", tone.onDark ? "dark" : "light");
    /* ---------- FEAT-121：液态玻璃的光学令牌（按**背景实际明度**给，不按 mode） ----------
       本轮的两个用户反馈（浅底看不出玻璃 / 拖透明度没反应）中，前者根因不在模糊半径：
       四套预定义背景都是平滑渐变，模糊在平滑面上不产生任何可读差异；而旧值的
       「白填充 + 白高光 + 白棱环」在浅底上是三层白叠三层白。
       真正能把玻璃「立起来」的只有三件事，这里逐个给值：
         ① 背后的明度位移（--glass-brightness/contrast）—— 玻璃区域比周围亮/暗一档；
         ② 填充与背景的明度差（见 fillColor：浅底压暗 12%、深底提亮 12%）；
         ③ 上缘镜面 / 下缘暗壁这对 1px 硬边（--liquid-specular / --liquid-depth）——
            板厚只能靠这两条色差读出来，浅底上白边无效，必须是**暗**的下缘。
       数值来源：浅底 #ecf3f0 上亮度差 < 2% ⇒ 无感；压一档（~6~10%）后板面可辨，
       且文字对比不受影响（文字色对玻璃等效底色现算，见 glassRgb）。 */
    const light = onLightBg.value;
    /* FEAT-298：分级与棱色改由**注册表**下发（theme/materials.ts 的 grade / rim）。
       以前这里是写死的两套数（液态专用），换个材质就得改 store —— 违背 FEAT-252
       「加材质 = 加一条注册」的契约。现在每种材质自带它的分级表，store 只负责
       按背景**实际明度**挑浅/深那一档并写下去。
       ⚠ 内联值会盖掉 CSS 类里的同名令牌，所以 CSS 里的值只是「store 没跑起来时」的兜底。 */
    const matDef = getMaterial(material.value);
    const grade = (matDef.grade ?? { light: [1, 1], dark: [1, 1] } as const)[
      light ? "light" : "dark"
    ];
    body.style.setProperty("--glass-brightness", String(grade[0]));
    body.style.setProperty("--glass-contrast", String(grade[1]));
    const rim = matDef.rim?.[light ? "light" : "dark"];
    if (rim) {
      body.style.setProperty("--liquid-specular", rim.specular);
      body.style.setProperty("--liquid-depth", rim.depth);
    }
    body.style.setProperty(
      "--liquid-shadow-out",
      light
        ? "0 1px 2px rgba(20,40,32,0.10), 0 16px 32px -18px rgba(20,40,32,0.42)"
        : "0 1px 2px rgba(0,0,0,0.18), 0 18px 36px -18px rgba(0,0,0,0.55)",
    );
    /* FEAT-105：墙板玻璃的填充。
       关键认知：**玻璃板不是“组件色的半透明”，而是“白玻璃”**。
       参考图里每一块板都是浅灰发白、半透明、能透出壁纸 ——
       这是真玻璃的样子（无色，只折射/散射光）。
       如果用组件色（深色系）做半透明，得到的是“深色塑料片”：
       在深色底上糊成一片，壁纸的光完全透不出来。

       所以：填充 = 白 + 极淡的组件色调（保留一点主题色相），
       alpha 跟着**底色明度**走：底越深，白玻璃越明显（透出壁纸）；底越亮，白玻璃越淡
       （否则白玻璃 + 白底 = 没有板，只有“脏”）。 */
    const panelTone = rgbToHex(
      mixRgb(hexToRgb(compColorTemp.value), [255, 255, 255], 0.86),
    );
    const panelAlphaValue = isDark.value ? 0.2 : 0.5;
    body.style.setProperty(
      "--panel-glass-fill",
      `rgba(${hexToRgb(panelTone).map((v) => Math.round(v)).join(",")},${panelAlphaValue})`,
    );

    /* FEAT-110：widget 玻璃的“白玻璃层”比例 —— **按背景实际明度给，不写死**。
       实测（.visual/probe-line-visibility.cjs）：
         深背景（松绿/深色渐变）下白层 30% 会把主题色洗成脏灰，22% 才既保留松绿又 ≥3:1；
         亮背景（启动封面）下 22% 不够，板面只有 2.54:1，需要 34% 才回到 ≥3:1。
       这就是“CSS 猜不出背后明度、而 store 知道”的典型场景。
       判据：**背景图取亮端分位（P95）**，其余取均值 —— 壁纸是渐变的（落日图天空
       亮部远高于均值），widget 板要能在最亮的那片上也被看清。
       这是 widget 专用令牌，不碰全局的 --color- 与 --float- 令牌，老用户外观不受影响。 */
    let bgLumW: number;
    if (bgStyle.value === "image" && bgImageBands.value?.length) {
      /* 壁纸亮度要按**上屏后的呈现**算：图片 → 透明度（bgOpacity）→ 底色 → 遮罩。
         遮罩（FEAT-094，上重下轻）会把亮部压下去，不折算就高估了背景亮度。
         取最亮的一档（P95）—— widget 板要能在壁纸最亮那片上也被看清。 */
      const scrim = SCRIM_RGB;
      const base = hexToRgb(bgColorTemp.value);
      const bands = bgImageBands.value.map((b) =>
        mixRgb(mixRgb(b, base, 1 - bgOpacity.value), scrim, SCRIM_MEAN_ALPHA),
      );
      bgLumW = relLum(bands[bands.length - 1]);
    } else {
      bgLumW = relLum(effectiveBg.value);
    }
    body.style.setProperty("--w-glass-white", bgLumW < 0.22 ? "16%" : "30%");
  }
  /* effectiveBg / bgImageBands 已在依赖里（背景明度变化会重算白玻璃层比例） */
  watch([compColor, compAlpha, effectiveBg, material, bgImageBands], applyCompColor, { immediate: true });

  /* ---------- FEAT-087：品牌色 / 语义色族下发 ----------
     组件里已把硬编码色值注册成 var(--color-*)（codemod 扫描替换），
     这里用同一个 sat() 管线重发一遍 —— 饱和度滑块一处生效，
     按钮/链接/圆点/进度条/危提示全部跟着变，风格自然统一。
     基值与 main.css :root 保持一致（saturation=1 时与旧版逐像素相同）。 */
  function applyAccentVars() {
    if (typeof document === "undefined") return;
    const body = document.body;
    const P = "#e8a33d"; // 品牌主色（main.css :root --color-primary）：FEAT-094 由蓝改「落日金」
    const PH = "#f2b355";
    /* 金底白字只有 2.16:1 ⇒ 填充类必须配墨字；金色当**文字**写在深玻璃上时
       用浅金档 #ffd9a0（≈7:1），不能直接用填充金（≈3.7:1 不够 4.5）。 */
    const PRIMARY_TEXT = "#ffd9a0";
    const ON_PRIMARY = "#2a1a08";
    const LINK_LIGHT = "#8a5a12"; // 浅背景上的链接（深金）
    const D = "#d13438";
    const DH = "#b92e33";
    const OK = "#15803d";
    const OKV = "#16a34a"; // 进度/成功强调绿
    const W = "#b45309";
    /* 品牌主色 + candy 色板走**饱和度 → 色温**双管线（审美色，可以被染色温）。
       语义色族（成功绿/危险红/警示橙）只走饱和度、**绝不接色温**：
       色温是沿色相轴推的，危险红推暖就成橙红、成功绿推冷就成青绿，
       状态色的含义会被染色改掉。饱和度无此问题（红仍是红，只改浓淡）。 */
    body.style.setProperty("--color-primary", temp(P));
    body.style.setProperty("--color-primary-hover", temp(PH));
    /* FEAT-094 新增两档：金填充上允许读的文字色 / 深底上的金色文字档 */
    body.style.setProperty("--color-on-primary", ON_PRIMARY);
    body.style.setProperty("--color-primary-text", temp(PRIMARY_TEXT));
    body.style.setProperty("--color-link-text-light", LINK_LIGHT);
    body.style.setProperty("--color-danger", sat(D));
    body.style.setProperty("--color-danger-hover", sat(DH));
    /* 成功/警示色在 main.css 里是**模式双值**（深色提亮）——这里必须镜像同一套基值，
       否则内联覆写会把深色档压回浅色档（曾把「已入库」徽标的亮绿 #4ade80
       改成深绿 #15803d，对比度回落，被逐像素回归抓到）。 */
    body.style.setProperty("--color-ok", sat(isDark.value ? "#4ade80" : OK));
    body.style.setProperty("--color-warn", sat(isDark.value ? "#fbbf24" : W));
    /* “实底”系列：组件原本硬编码的深色档（白字/亮底配套），不随模式变
       —— 保持与旧版逐像素一致，同时仍受饱和度统一控制 */
    body.style.setProperty("--color-ok-solid", sat(OK));
    body.style.setProperty("--color-warn-solid", sat(W));
    body.style.setProperty("--color-ok-vivid", sat(OKV));
    /* 深底上的语义文字色：单独一档（提亮档）。
       浅色档的 #e03131 在深绿玻璃上仅 3.7:1（11px 文字不达 AA），
       此处给 AA 亮红；仍走同一饱和度管线，亮度锁定所以对比恒定 */
    body.style.setProperty("--color-ok-text", sat(isDark.value ? "#6ed27a" : "#2f9e44"));
    body.style.setProperty("--color-danger-text", sat(isDark.value ? "#f87171" : "#c92a2a"));
    body.style.setProperty("--color-warn-text", sat(isDark.value ? "#f59e0b" : "#b45309"));
    /* FEAT-105：糖果彩虹色板（--candy-*）六个令牌已不再下发 ——
       唯一消费者是 hero 横幅 / 入口卡 / 回忆故事卡的渐变底，那三处已改成
       模块页头 + 数据带 + 裸照片卡。主题滑块从此只影响还在用的色族，
       不会再推一批没人读的变量（每帧 6 次 setProperty）。 */
    /* 玻璃卡语境的链接色（Q5=A 的 Bug 修复）：**按玻璃等效底色现算**，不再用 isDark 二分。
       旧写法给一个固定深金（LINK_LIGHT #8a5a12），但链接实际落在玻璃上 —— 浅玻璃 +
       恒定 dark mode 正好是最差组合，实测 5 套预设只有 2.20~2.64:1（AA 需 4.5:1），
       Home 的「进入 →」因此发灰看不见。现在深底自动用浅金档（观感零变化），
       浅底固定金相、在亮度轴上扫到首个达标色（utils/color.ts 的 linkOnGlass）。 */
    body.style.setProperty("--color-link", sat(linkOnGlass(rgbToHex(glassRgb.value))));
  }
  // temperature 已钉死为 0（色温模块停用），不再作为依赖 —— 少一个 watch 触发源
  watch([saturation, isDark, glassRgb], applyAccentVars, { immediate: true });

  /** 组件色调按透明度渲染：容器 / 次级面板 / 弹层（液态经 fillColor 提亮，见上） */
  function compFill(alpha: number) {
    return hexToRgba(fillColor.value, alpha);
  }
  const glassFill = computed(() => compFill(containerAlpha.value));
  const panelFill = computed(() => compFill(panelAlpha.value));
  const dialogFill = computed(() => compFill(dialogAlpha.value));

  /** 卡片底色（颜色值）：即玻璃填充 */
  const cardBg = computed(() => compFill(containerAlpha.value));
  /** 卡片描边（颜色值）：玻璃边缘内高光，方向随等效底色明暗 */
  const cardBorder = computed(() => glassTone.value.border);
  /** 普通卡片关闭 backdrop-filter；液态保留模糊 + 饱和 + **明度/对比位移**。
   *  内联 cardStyle 会覆盖 CSS 规则，所以这里必须与材质同步下发 "none"。
   *
   *  FEAT-121：多出来的 brightness/contrast 是“浅色看不出玻璃”的第二条修复 ——
   *  背景若是一片平滑渐变（四套预定义全是），模糊本身是**零信息**（模糊平滑面 = 平滑面）；
   *  真正能把玻璃区域从周围分开的是 tonal shift。
   *  两个令牌由 applyCompColor 按背景明度下发（浅 .97 / 深 1.06），
   *  类路径（main.css）引用同一对令牌，两条路径不会跑偏。 */
  const glassBackdrop = computed(() => materialBackdropCss(material.value));

  /** 卡片/容器整套样式（内联 style 直接消费）：材质两件套。
   *  液态的高光/光池/暗角全部引用全局令牌（--liquid-highlight 等 + ::before/::after 层），
   *  这里只下发「内联路径独有的那一部分」：模糊与填充。
   *  —— 材质层的元素级 mask/滤镜走伪元素，cardStyle 不重复它们，
   *  避免同一样式在类路径与内联路径下画出两套不同的光学。 */
  const cardStyle = computed(() => ({
    backgroundColor: cardBg.value,
    /* 描边/阴影不再内联：内联 border/box-shadow 会盖掉 :hover 的 border-color 与
       var(--shadow-2)。所有 cardStyle 消费方都挂了 .glass-card，统一由类规则下发。 */
    /* 修补：内联路径此前缺 -webkit- 前缀，Safari/WebView 下零模糊 */
    WebkitBackdropFilter: glassBackdrop.value,
    backdropFilter: glassBackdrop.value,
  }));

  /** 弹窗面板变量包（--pm-*）：Home 基本信息弹窗与 ThemeDialog 共用（FEAT-086）。
   *  弹层 = 玻璃 + 高模糊 + 三级深阴影；颜色随组件色调/材质实时重推。 */
  const dialogVarStyle = computed(() => ({
    background: dialogFill.value,
    WebkitBackdropFilter: glassBackdrop.value,
    backdropFilter: glassBackdrop.value,
    boxShadow: "var(--shadow-3)",
    border: `1px solid ${cardBorder.value}`,
    color: textColor.value,
    "--pm-text": textColor.value,
    "--pm-label": subTextColor.value,
    "--pm-hint": subTextColor.value,
    "--pm-input-bg": compFill(0.34),
    "--pm-input-border": cardBorder.value,
    "--pm-input-disabled-bg": compFill(0.16),
    "--pm-btn-bg": compFill(0.2),
    "--pm-btn-color": textColor.value,
    "--pm-btn-hover": compFill(0.32),
    "--pm-soft-border": cardBorder.value,
    "--pm-danger-hover": "color-mix(in srgb, var(--color-danger) 22%, transparent)",
  }));

  /**
   * 当前背景 + 当前组件透明度下，「最差的那条色带」上的文字对比（FEAT-094）。
   * 主题弹窗把它如实显示在透明度滑块下面 —— 是这个值（而不是拍脑袋的下限）
   * 决定用户能不能把透明度拉到 0：背景越均匀、越暗，这个值越高，0 就真的可行。
   * 放在 effectiveBg / fillColor 之后声明：computed 虽惰性，但同层 watch 可能提前触发。
   */
  const readability = computed(() => {
    const scrim = rgbToHex(SCRIM_RGB);
    /* 背景图：色带要按**实际呈现**折算 —— 先按 bgOpacity 叠到底色上，再过一层遮罩（取端点均值）。
       直接用原始壁纸色带会把读数报得过于悲观（实测过：真实 6.7:1 被报成 1.5:1，等于误报）。 */
    const imageBands = (bgImageBands.value ?? []).map((b) =>
      mixRgb(mixRgb(b, hexToRgb(bgColorTemp.value), 1 - bgOpacity.value), hexToRgb(scrim), SCRIM_MEAN_ALPHA),
    );
    const bands: Rgb[] =
      bgStyle.value === "gradient"
        ? [hexToRgb(gradFromTemp.value), hexToRgb(gradMidTemp.value), hexToRgb(gradToTemp.value)]
        : bgStyle.value === "image" && imageBands.length
          ? imageBands
          : [hexToRgb(bgColorTemp.value)];
    const avg =
      bgStyle.value === "gradient"
        ? gradientAverage(
            hexToRgb(gradFromTemp.value),
            hexToRgb(gradMidTemp.value),
            hexToRgb(gradToTemp.value),
          )
        : bgStyle.value === "image"
          ? mixRgb(effectiveBg.value, hexToRgb(scrim), SCRIM_MEAN_ALPHA)
          : effectiveBg.value;
    return glassBandContrast(bands, avg, fillColor.value, effectiveAlpha.value);
  });

  return {
    mode,
    compColor,
    compAlpha,
    saturation,
    material,
    widgetMaterial,
    widgetWash,
    bgStyle,
    bgColor,
    gradFrom,
    gradMid,
    gradTo,
    gradAngle,
    bgOpacity,
    bgImage,
    layerBase,
    layerImage,
    layerScrim,
    bgImageEff,
    isStartupCover,
    isDark,
    textColor,
    subTextColor,
    onBgColor,
    onBgSubColor,
    onBgDark,
    cardStyle,
    cardBg,
    cardBorder,
    readability,
    compFill,
    glassFill,
    panelFill,
    dialogFill,
    dialogVarStyle,
    persist,
    saveImage,
    reset,
    setMode,
    applyPreset,
  };
});
