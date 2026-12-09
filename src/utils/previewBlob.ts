/**
 * 预览传输层 base64 → Blob（P2）
 * ===================================================================
 * 后端（Python `/preview` → Rust `ai_preview`）回传的是 `data:image/jpeg;base64,...`
 * 的 **data URL**。base64 相对原始字节有 ~33% 膨胀，且在本页里会被 LRU 缓存与
 * `<img>` 同时持有成「不可回收的大字符串」，滑杆高频换图时 GC 卡顿明显。
 *
 * 这里把 dataURL 在**消费边界**立即转成二进制 `Blob`，展示用 `URL.createObjectURL`
 * 生成的短句柄（几十~百来字节），缓存只留 `Blob`。这样：
 *   - 大 base64 字符串不再在 JS 堆常驻（只转一次就丢）；
 *   - `Blob` 是二进制、约小 25%，可被 GC；
 *   - objectURL 在用完/替换时 `revokeObjectURL` 撤销，不泄漏。
 *
 * 说明：这是「传输层」在前端一侧的收敛；Python→Rust 的 HTTP/JSON 仍是 base64，
 * 若要连 IPC 也走原始字节，需 Rust 改回 `tauri::ipc::Response` 原始响应（另议）。
 */

/** 把 `data:<mime>;base64,<data>`（或 URL 编码的非 base64 data URL）解析成 Blob。 */
export function dataUrlToBlob(dataUrl: string): Blob {
  const comma = dataUrl.indexOf(",");
  if (comma < 0) throw new Error("不是合法的 data URL（缺少逗号分隔符）");
  const header = dataUrl.slice(0, comma);
  if (!header.startsWith("data:")) throw new Error("不是合法的 data URL（缺少 data: 前缀）");
  const data = dataUrl.slice(comma + 1);
  const isBase64 = /;base64/i.test(header);
  // header = "data:image/jpeg;base64" → 去掉 "data:" 再取分号前的 mime
  const mime = header.slice(5).split(";")[0] || "application/octet-stream";

  let bytes: Uint8Array;
  if (isBase64) {
    const bin = atob(data);
    bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
  } else {
    const txt = decodeURIComponent(data);
    bytes = new Uint8Array(txt.length);
    for (let i = 0; i < txt.length; i += 1) bytes[i] = txt.charCodeAt(i);
  }
  return new Blob([bytes], { type: mime });
}

/** 当前环境是否支持 `URL.createObjectURL`（浏览器支持；SSR/部分单测环境不支持）。 */
export function canUseObjectURL(): boolean {
  return typeof URL !== "undefined" && typeof URL.createObjectURL === "function";
}

/**
 * `Blob` → 展示用 URL（objectURL）。
 * 环境不支持 `createObjectURL` 时回退到 `fallbackDataUrl`（保证仍能显示）。
 */
export function blobToDisplayUrl(blob: Blob, fallbackDataUrl: string): string {
  if (!canUseObjectURL()) return fallbackDataUrl;
  try {
    return URL.createObjectURL(blob);
  } catch {
    return fallbackDataUrl;
  }
}

/** 只撤销 `blob:` 开头的 objectURL；dataURL / 空值 / 普通路径安全跳过。 */
export function revokeDisplayUrl(url: string | null | undefined): void {
  if (!url || !url.startsWith("blob:")) return;
  if (typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
    try {
      URL.revokeObjectURL(url);
    } catch {
      /* 撤销失败不影响主流程 */
    }
  }
}
