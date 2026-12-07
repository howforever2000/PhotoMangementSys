/**
 * 疑似废片识别（FEAT-237）的类型定义
 *
 * 与 Rust `junk.rs` 的 JunkRules / JunkHit / JunkReport 一一对应；
 * 字段命名保持后端 snake_case（invoke 返回不转 camelCase，与 dedupe 类型同一风格）。
 */

/** 用户可勾选的废片规则（键名 = 后端判定原因键，展示层直接复用） */
export interface JunkRules {
  /** 全图失焦（只有低频） */
  blurry: boolean;
  /** 过暗无细节 */
  too_dark: boolean;
  /** 人物失焦（人脸模糊） */
  face_blurry: boolean;
  /** 人物闭眼（一半以上可判人脸闭合） */
  eyes_closed: boolean;
}

/** 命中一张废片的原因明细 */
export interface JunkHit {
  path: string;
  file_name: string;
  album_id: number | null;
  /** 命中的规则键（"blurry" / "too_dark" / "face_blurry" / "eyes_closed"） */
  reasons: string[];
  /** 指标快照（null = 未测） */
  sharpness: number | null;
  avg_luma: number | null;
  face_blur_avg: number | null;
  eyes_closed_ratio: number | null;
  person_partial: boolean | null;
  parent_dir: string;
}

/** 废片扫描报告（纯内存返回，不落库） */
export interface JunkReport {
  /** ⚠️ 线上载荷里 rules 的键是 **camelCase**（后端 JunkRules 带 rename_all），
   *  与本类型声明的 snake_case 不同 —— 面板不消费这个字段，别照它做逻辑。
   *  除 rules 外，报告与命中行的字段全部是 snake_case（BUG-2026-1205-006）。 */
  rules: JunkRules;
  total: number;
  /** 参与判定的照片数（排除截图/文字类之后） */
  scanned: number;
  /** 勾了规则但库里还没有对应指标的照片量 */
  missing_metrics: number;
  hits: JunkHit[];
  elapsed_ms: number;
}

/** 一次判定的进度载荷（后端 `junk-run-progress` 事件） */
export interface JunkRunProgress {
  /** judge（先行判定）/ backfill（补测中）/ done（完成） */
  stage: "judge" | "backfill" | "done" | string;
  /** 两条腿合并口径 */
  done: number;
  total: number;
  /** 已成功补上的张数 */
  filled: number;
  /** 一行进度文案 */
  message: string;
  /**
   * 当前命中张数（补测中只更新这个数字，不带列表）。
   *
   * 为什么要单独一个字段：命中两千多张时，`report.hits` 序列化后是 MB 级，
   * 每 2.5s 发一条会让前端每 2.5s 重建两千多行 DOM，界面卡到点不动导航。
   */
  hitsTotal?: number;
  /** 增量结果：**仅在 judge 首判与 done 终判时携带**，补测中为 null */
  report: JunkReport | null;
  toneDone: number;
  toneTotal: number;
  faceDone: number;
  faceTotal: number;
}

/** 一次判定的最终结果（`junk_run` 返回） */
export interface JunkRunOutcome {
  report: JunkReport;
  /** 本轮排队待补测张数 */
  candidates: number;
  filled: number;
  failed: number;
  cancelled: boolean;
  elapsedMs: number;
}

/** 规则键 → 展示名（勾选面板与命中徽章共用，避免两份文案漂移） */
export const JUNK_RULE_LABELS: Record<keyof JunkRules, string> = {
  blurry: "全图失焦",
  too_dark: "过暗无细节",
  face_blurry: "人物失焦",
  eyes_closed: "人物闭眼",
};

/** 规则键 → 一句话判定依据（勾选面板的副文案） */
export const JUNK_RULE_HINTS: Record<keyof JunkRules, string> = {
  blurry: "全图只有低频、拉普拉斯方差 < 30",
  too_dark: "平均亮度 < 35，暗部无细节",
  face_blurry: "检出人脸但清晰度 < 40",
  eyes_closed: "一半以上可判人脸闭眼（眼块过暗/过糊不参与判定，需下载闭眼模型）",
};

/** 「人物半截」规则已移除（2026-12-05）：半身像/贴边构图是正常拍法。
 *  旧 localStorage 里可能还存着这个键，读进来时剥掉（stores/junk.ts 迁移）。 */
export function migrateLegacyRules(parsed: Record<string, unknown>): Partial<JunkRules> {
  const { person_partial: _drop, ...rest } = parsed as Record<string, unknown>;
  return rest as Partial<JunkRules>;
}
