/**
 * 剪贴板写入（统一实现）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么要有这个模块
 * ──────────────────────────────────────────────────────────────────────────
 * 项目里已有三份几乎相同的剪贴板降级实现：
 *   · `ImportErrorsDialog.vue:195` —— clipboard API → textarea execCommand
 *   · `DataWindowApp.vue:123`       —— 同上（多了 position:fixed;opacity:0）
 *   · `OcrTool.vue:97`              —— 同上（多了 isSecureContext 判定）
 *
 * 三份各写一遍的代价：WebView2 的 clipboard 在非安全上下文/失焦时会失败，
 * 三处的降级细节又不一致（有的漏 `isSecureContext` 判定、有的样式不同），
 * 表现为「有时能复制有时不能」。这里收敛成一处。
 *
 * 降级路径为什么用 textarea + execCommand：
 *   WebView2 在非安全上下文里 `navigator.clipboard` 不存在，
 *   而 `document.execCommand("copy")` 虽然是废弃 API，但在这套 WebView 里仍可用。
 *
 * 本模块只做纯 DOM 操作，不碰 Vue / Tauri。
 */

/**
 * 写文本到剪贴板
 *
 * @param text 要复制的文本
 * @returns true = 已复制；false = 两条路径都失败（调用方要提示用户手动复制）
 */
export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  // 优先走 clipboard API：非安全上下文下它不存在或抛错
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      /* 落到降级路径 */
    }
  }
  return legacyCopy(text);
}

/**
 * 降级复制：临时 textarea + execCommand
 *
 * textarea 必须是「可见但透明」且在文档里，否则 WebView2 不认它是可选中的目标。
 */
function legacyCopy(text: string): boolean {
  let ta: HTMLTextAreaElement | null = null;
  try {
    ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none";
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    if (ta) document.body.removeChild(ta);
  }
}

/**
 * 把一组路径拼成「每行一条」的清单文本
 *
 * 用 CRLF 换行：Windows 记事本与 Excel 对 LF-only 的 TSV 兼容性差。
 */
export function pathsToText(paths: readonly string[]): string {
  return paths.join("\r\n");
}
