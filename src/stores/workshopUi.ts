/**
 * 创意工坊界面状态 store（FEAT-150 后台化）
 *
 * 为什么单独存一份 UI 状态：
 *   - `App.vue` 的 `<router-view/>` 没有 keep-alive，离开 `/workshop` 组件即销毁；
 *     若工具选择 / 素材托盘留在组件局部 ref，切页再回来会被重置回压缩工位、托盘清空。
 *   - 但「后台任务继续跑」这件事已经由后端 job + `compressTask`/`aiStudio` store 保证，
 *     这里只需把"用户上次在哪、带了哪些照片"这层很薄的视图状态也提出来，两者配合才是
 *     完整的「切页不打断」：任务在跑、回来还停在原工位、圆点提示运行中。
 */
import { defineStore } from "pinia";
import { primaryTool, WORKSHOP_TOOL_IDS } from "../utils/toolCatalog.ts";
import { loadRailLayout, saveRailLayout } from "../utils/railLayout.ts";

/**
 * 创意工坊工具 id：与 `op_catalog.json` 同域（FEAT-168）。
 * 原手写联合里有 `local_reshape` / `ai_*` 前缀，与 Python 作业名
 * `face_reshape` / `journal` 双 id 漂移，现已统一。
 */
export type WorkshopToolId = string;

/** 运行期校验：新增工具只要进了 catalog，这里自动可用。 */
export function isWorkshopTool(id: string): boolean {
  return WORKSHOP_TOOL_IDS.includes(id);
}

interface WorkshopUiState {
  /** 上次选中的工具（离开页面再回来恢复，不重置到压缩） */
  active: WorkshopToolId;
  /** 素材托盘（跨工具 / 跨页面切换保留） */
  tray: string[];
  /**
   * 左侧导航是否收起为图标轨。
   *
   * 收起后图标仍然可点 —— 收起是为了「把宽度还给工作区」，不是「禁用导航」。
   * 与工作台两侧栏同一套持久层（`pm-rail-layout`），三处收纳状态各记一格。
   */
  navCollapsed: boolean;
  /**
   * 「在创意组合中打开」的待执行交接。
   *
   * 为什么需要一个格：工具面板里的状态（如加边框的版式）不在 URL 里，
   * 也不属于工作台 store 的域。带上 2KB 版式 JSON 走 query 会让地址栏/history
   * 变脏且易被截断，所以只在本会话内寄存一次；工作台落地时取走（take）。
   */
  chainHandoff: {
    op: string;
    params: Record<string, string | number | boolean>;
    /**
     * true = 合并进当前链条（只更新那一步）；false = **重置成只含这一步**。
     *
     * 2026-12-13 用户口径：「我只是把工具导入到工作台就会出现之前的小工具组合，
     * 这里应该无记忆，退出就默认」—— 导入 = 干净起步（replace）；
     * 但「从链条里那一张步骤卡打开加边框改版式」是同一个工具的回程，
     * 重置会把用户已搭好的其它步骤删掉，所以那一条路径用 merge。
     */
    merge: boolean;
  } | null;
  /**
   * 带版式的工具（加边框 / 拼图）「当前版式」的副本（JSON 字符串，空 = 用户还没动过）。
   *
   * 为什么放在 store 而不是工具组件内部：「在创意组合中打开」按钮在工坊页头，
   * 它拿不到子组件里的局部 ref。工具把版式同步到这里，页头只读不写；
   * 不持久化（真正的持久化是各工具自己那份 localStorage）。
   * `frameDraftTool` 记录这份版式来自哪个工具（FEAT-274）：创意组合里加边框与拼图
   * 都有版式步，回程同步时要写回对应算子的那一步，不能张冠李戴。
   */
  frameDraft: string;
  frameDraftTool: "frame" | "collage";
  /** 本次进带版式工具是为了改「链条里那一步」的版式（决定回程是 merge 还是 replace） */
  frameEdit: boolean;
}

export const useWorkshopUiStore = defineStore("workshopUi", {
  state: (): WorkshopUiState => {
    /* 折叠状态跨会话记住；读失败一律回展开（记忆是增强，不该挡住使用） */
    const rails = loadRailLayout();
    return {
      active: primaryTool().id,
      tray: [],
      navCollapsed: rails.workshopNav,
      chainHandoff: null,
      frameDraft: "",
      frameDraftTool: "frame",
      frameEdit: false,
    };
  },

  actions: {
    setActive(id: WorkshopToolId): void {
      this.active = id;
    },
    setTray(list: string[]): void {
      this.tray = list;
    },
    addPhotos(list: string[]): void {
      this.tray = [...new Set([...this.tray, ...list])];
    },
    removePhoto(path: string): void {
      this.tray = this.tray.filter((p) => p !== path);
    },
    clearTray(): void {
      this.tray = [];
    },
    /** 收起 / 展开左侧导航，并记住这次收纳 */
    toggleNav(): void {
      this.navCollapsed = !this.navCollapsed;
      saveRailLayout({ workshopNav: this.navCollapsed });
    },
    /** 寄存一次「带参数进创意组合」的交接（如加边框的版式） */
    setChainHandoff(
      op: string,
      params: Record<string, string | number | boolean>,
      merge = false,
    ): void {
      this.chainHandoff = { op, params, merge };
    },
    /** 带版式工具同步当前版式副本（页头的「在创意组合中打开」要用）；tool 记录来源工具 */
    setFrameDraft(json: string, tool: "frame" | "collage" = "frame"): void {
      this.frameDraft = json;
      this.frameDraftTool = tool;
    },
    /** 标记：这次进加边框是改链条里那一步（回程合并，不重置链条） */
    setFrameEdit(on: boolean): void {
      this.frameEdit = on;
    },
    /** 取走「是否改链条那一步」的标记（取一次就清，避免下次导入误判） */
    takeFrameEdit(): boolean {
      const v = this.frameEdit;
      this.frameEdit = false;
      return v;
    },
    /** 取走交接（只能取一次：否则回去再进工作台会把旧版式反复盖上去） */
    takeChainHandoff(): {
      op: string;
      params: Record<string, string | number | boolean>;
      merge: boolean;
    } | null {
      const h = this.chainHandoff;
      this.chainHandoff = null;
      return h;
    },
  },
});
