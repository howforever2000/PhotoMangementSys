/**
 * 模型下载项的「归属分区」（FEAT-165）
 *
 * Rust 的 `model_dl` 下载表是**一张表**：相册识别的语义 / 人脸 / OCR / 人物检测，
 * 以及创意工坊的本地增强模型（`local-esrgan` / `local-faceparse` 等）都登记在里面，
 * 因此天然共用同一套下载器（多镜像、断点续传、进度、取消）。
 *
 * 但「共用下载器」不等于「共用入口」：扫描侧的 📦 模型管理只该关心识别链路，
 * 创意工坊的模型要回创意工坊下。两边若各自写一份过滤条件，很快就漂移
 * （一边忘了排除、另一边忘了包含）。所以归属判定集中在本文件 —— 纯函数、可测，
 * 视图层只拿结果渲染。
 *
 * 判定口径：注册名以 `local-` 开头 = 创意工坊（本地增强）模型；
 * 其余 = 扫描 / 识别链路模型。`openvino-runtime` 是运行时组件（FEAT-136），
 * 归「加速分配」分区单独管，两个模型列表都不该出现它 —— 于是在这里统一剔除，
 * 免得某个入口忘了过滤，把它算进「缺失 / 未就绪」。
 */

/** 两个产品分区：相册识别链路 / 创意工坊本地增强 */
export type ModelArea = "scan" | "workshop";

/** 创意工坊本地增强模型的注册名前缀（与 `model_dl.rs` 的 `local-*` 一致） */
export const WORKSHOP_MODEL_PREFIX = "local-";

/**
 * Python 侧模型 id → Rust 下载表注册名（同一批模型两套命名，FEAT-165 遗留）。
 *
 * 集中在这一处：`LocalModelHint`（下载行）、工作台「缺本地模型」判定、跨语言同步测试
 * 都读它。以前映射写死在 `LocalModelHint.vue` 的 `DL_NAMES` 里，别处要用就得再抄一份
 * 或者硬编码某个模型名（如深度模型），抄歪了就是「列表里有、判定里没有」。
 *
 * 注：GFPGAN 人脸修复已随功能下线（Python 清单与 Rust 下载表均已移除该项），
 * 这里不再登记 `gfpgan_1.4` 的映射。
 */
export const PYTHON_MODEL_DOWNLOAD: Readonly<Record<string, string>> = {
  real_esrgan_x4: "local-esrgan",
  face_parsing_r34: "local-faceparse",
  face_landmark_68: "local-landmark",
  paddleocr_rec: "local-ocr-rec",
  depth_v2_small: "local-depth-v2-small",
};

/** 深度模型（光影重建 / 景深虚化共用）在 Rust 下载表里的注册名 */
export const DEPTH_MODEL_DOWNLOAD = PYTHON_MODEL_DOWNLOAD.depth_v2_small;

/** Python 模型 id → 下载项注册名；未登记的 id 返回 undefined（调用方跳过即可，不编一个假名字）。 */
export function downloadNameOf(modelId: string): string | undefined {
  return PYTHON_MODEL_DOWNLOAD[modelId];
}

/** 一组 Python 模型 id → 去重且保序的下载项注册名（未登记的 id 自动跳过）。 */
export function downloadNamesOf(modelIds: readonly string[]): string[] {
  const out: string[] = [];
  for (const id of modelIds) {
    const name = downloadNameOf(id);
    if (name && !out.includes(name)) out.push(name);
  }
  return out;
}

/**
 * 运行时组件：不是模型，只有在「加速分配」分区里才谈得上开关与下载。
 * 两处入口各说一套状态是 FEAT-133 留下的教训。
 */
export const RUNTIME_COMPONENTS: ReadonlySet<string> = new Set(["openvino-runtime"]);

/** 某个下载项是不是创意工坊（本地增强）模型 */
export function isWorkshopModel(name: string): boolean {
  return name.startsWith(WORKSHOP_MODEL_PREFIX);
}

/**
 * 可选组件：挂在创意工坊分区里，但**不参与「全部就绪 / 缺失 N 项」的统计**。
 *
 * 判定理由：RAW 解码包不装也能看图（相册读相机内嵌预览），把它算进「缺失」会让
 * 每个工坊用户的顶部横幅永远显示「缺 1 个组件」，逼着人下 2MB 就为消掉一个红点。
 * 列表里照常出现（带「可选」标签 + 自己的下载按钮）。
 */
export const OPTIONAL_PACKS: ReadonlySet<string> = new Set(["local-raw-codec"]);

/** 某个下载项是不是可选组件 */
export function isOptionalPack(name: string): boolean {
  return OPTIONAL_PACKS.has(name);
}

/** 某个下载项是不是运行时组件（不参与任何模型列表） */
export function isRuntimeComponent(name: string): boolean {
  return RUNTIME_COMPONENTS.has(name);
}

/**
 * 按分区筛下载项；保持入参顺序（列表顺序即 UI 顺序）。
 * 运行时组件一律剔除 —— 调用方不必再各自过滤一次。
 */
export function modelsInArea<T extends { name: string }>(list: readonly T[], area: ModelArea): T[] {
  return list.filter(
    (d) => !isRuntimeComponent(d.name) && isWorkshopModel(d.name) === (area === "workshop"),
  );
}
