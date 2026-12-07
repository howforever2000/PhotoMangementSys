/**
 * 离线模型包（model.zip）的**唯一事实源** —— BUG-2026-1119-002
 *
 * 修前有两份逐字重复的常量：`settings/ModelDownloadsSection.vue` 与
 * `settings/ModelMissingDialog.vue` 各写一遍 URL 与「约 529MB」，于是三处口径互不相等：
 *   · UI 两处：`releases/download/v0.4.5/model.zip` + 「529MB」
 *   · README：同 URL 但「856MB」
 *   · Rust `model_dl::specs()` 实算：识别链路 **979.2MB**
 * 529MB 是 v0.4.2 的值（`feature-notes.json` 记「model.zip（v0.4.2，528.9MB）」），
 * v0.4.5 换 fp32 语义档后没跟着改 —— 典型的「同一个数字抄了两份、改了一处」。
 *
 * 本模块只放「描述离线包这个发布资产」的事实，不放任何视图逻辑：
 * 体积、URL、解压落点、装了什么。视图层（设置页 / 缺模型弹窗）只负责渲染它。
 *
 * ## 为什么 URL 钉在 v5.1.0（而不是 `releases/latest/download`）
 *
 * 5.1 时用的确实是稳定别名，理由见下：写死 `v0.4.5` 的后果是发了 5.0 之后这一行没人改，
 * 用户点「离线包」下到的是 0.4.5 的旧包（内含已下线的 fp16 语义档，装上去语义照样不可用），
 * 而且不会报错；稳定别名把「发版必须同步改 URL」这个人肉环节删掉了。
 *
 * **5.2 起反过来**：5.2 是**轻量包**（安装包不含模型，README 已写明），新 Release 不再
 * 上传 model.zip 与 openvino zip —— 这两个资产只存在于 v5.1.0 那个 Release。
 * 若继续用 `latest`，latest 一旦指向 5.2 就立刻 404。所以这里改成 v5.1.0 的**资产直链**。
 * 代价又变回「改资产要手动改这一行」：以后重新上传模型包时，务必同步改这里
 * （`src-tauri/src/model_dl.rs` 的 openvino 直链同理，已有单测钉住）。
 *
 * ## 体积为什么是「解压后」
 *
 * zip 的压缩后体积取决于打包时的压缩级别，代码无法从模型清单推出 —— 写死一个
 * 压缩后数字就会再次漂移。这里改为由 `specs()` 里 `expect_bytes` 之和推算
 * **解压后体积**（979MB），并明确标注「解压后」，用户对得上下载进度条上的总量。
 */

import { openExternalUrl } from "./openExternal.ts";

/** 离线包下载地址（**钉死在 v5.1.0 的资产直链**：5.2 轻量包起新 Release 不再上传 model.zip） */
export const OFFLINE_PACKAGE_URL =
  "https://github.com/howforever2000/PhotoMangementSys/releases/download/v5.1.0/model.zip";

/**
 * 离线包解压后的模型体积（十进制 MB，与 `ModelDownloadRows.vue` 的 `fmtMB`
 * 同口径 `bytes / 1e6`）。
 *
 * 来源：`src-tauri/src/model_dl.rs::specs()` 里识别链路 5 项 `expect_bytes` 之和
 * = 979,232,127 字节；与 `python/models/` 磁盘实算（979,259,539 字节）相差 27KB
 * （只有 `yolov8n-det.onnx` 的 expect_bytes 与实测文件有 27,412 字节偏差）。
 * FEAT-237 追加闭眼小模型 46,164 字节：识别链路 5 项 + eye-closed = 979,278,291，
 * 圆整后仍是 979MB —— 数字不变，但依据已更新。
 *
 * ⚠ 改动 `model_dl::specs()` 的识别链路模型后必须同步本常量 —— 这是唯一的
 * 「代码与文案会漂移」的地方，因此在这里显式写下推导依据，而不是留一个裸数字。
 */
export const OFFLINE_PACKAGE_UNPACKED_MB = 979;
/** 离线包覆盖的能力（展示用，顺序即用户心智里的重要性） */
export const OFFLINE_PACKAGE_CONTENTS: readonly string[] = [
  "语义模型 B/16（fp32 单档，754MB）",
  "人脸两档（det_10g + w600k_r50 / det_500m + w600k_mbf）",
  "人物检测 YOLOv8n（必需，缺它扫描链路不就绪）",
  "OCR 检测（PaddleOCR v4）",
];

/**
 * 离线包解压落点 —— 与 `vision::resolve_model_dir()` 同源：**所有安装形态只有一个目录**。
 *
 * 旧实现按安装形态分三种落点（内置目录可写就直接用 / 只读才硬链接到 app_data /
 * 轻量包直接落 app_data），于是「NSIS 按用户安装」的用户模型住在安装目录里——
 * 而 Tauri NSIS 升级默认「先卸载旧版再安装」，旧 uninstall.exe 会删掉上一版登记过的
 * `vcr\models\*`，每次升级模型都要重下（BUG-2026-1122-001）。
 *
 * 现在固定落应用数据目录：模型是用户数据、不是程序文件，卸载/覆盖安装/升级都不碰它；
 * 安装包里内置的模型启动时按缺失补进来（硬链接优先、跨卷复制、已存在不覆盖）。
 * 因此这里只保留一个落点，不再按安装形态分叉。
 */
export interface OfflinePackageTarget {
  /** 落点标识（保留字段便于视图层 v-for 渲染） */
  key: "user-data";
  /** 一行标题 */
  title: string;
  /** 具体的解压目标路径说明 */
  path: string;
  /** 为什么是这个路径（判据，供用户自查） */
  why: string;
}

/** Windows 上 app_data 的稳定写法（与 `tauri.conf.json` 的 identifier 一致） */
const APP_MODELS_DIR = "%APPDATA%\\com.photomanagementsys.app\\vcr-models";

export const OFFLINE_PACKAGE_TARGETS: readonly OfflinePackageTarget[] = [
  {
    key: "user-data",
    title: "所有安装形态（NSIS / MSI / 轻量包 / 全量包）",
    path: `${APP_MODELS_DIR}\\`,
    why: "模型固定落应用数据目录，卸载、升级、覆盖安装都不会删除；安装包内置的模型启动时自动按缺失补进来",
  },
];

/**
 * zip 内层的目录结构（前缀提醒：包内已是 vcr/models/…，不要再多套一层）
 *
 * 解压时把 `vcr\models\` **之下的内容**放进模型目录，不要再套一层 `vcr\models`。
 */
export const OFFLINE_PACKAGE_ARCHIVE_ROOT = "vcr\\models\\";

/** 「约 979MB（解压后）」—— 两处 UI 共用同一句，避免再出现两个体积 */
export function offlinePackageSizeText(): string {
  return `约 ${OFFLINE_PACKAGE_UNPACKED_MB}MB（解压后）`;
}

/**
 * 打开离线包下载页。
 *
 * 放在这里而不是各视图各写一遍 `import("@tauri-apps/plugin-opener")`：
 * 两处都要调，再各写一份就又回到「两份实现会漂移」的老路上。
 * 返回值只表达「尝试过打开」，失败由调用方决定怎么提示（各视图的 notify 不同）。
 */
export async function openOfflinePackagePage(): Promise<void> {
  await openExternalUrl(OFFLINE_PACKAGE_URL);
}

/**
 * 打开模型目录（`vocab` 之外的第二个自救入口：用户下完 zip 不想自己拼路径）。
 *
 * 目录用后端上报的真实值（`list_model_downloads` 不含路径，故由 `ai_get_*`
 * 之外的 `models_dir` 命令提供），拿不到就抛错让调用方提示，不猜路径。
 */
export async function openModelsDir(dir: string): Promise<void> {
  if (!dir) throw new Error("模型目录未知");
  const { invoke } = await import("@tauri-apps/api/core");
  await invoke("open_folder", { path: dir });
}
