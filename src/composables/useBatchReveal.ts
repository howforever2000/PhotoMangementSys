/**
 * useBatchReveal —— 按「条」分批显示长结果集，滚到底自动追加（替换分页器）
 * ===================================================================
 * 与 `useIncrementalReveal` 的分工（别合并，两者约束不同）：
 *   · `useIncrementalReveal`：按**像素预算**决定渲染几个「单元」（月 / 分组），
 *     服务的是「DOM 节点太多会卡」这一层，单元高度未知或差异大时用；
 *   · `useBatchReveal`：按**条数**分批，服务的是「一屏塞 10 条、翻页找不着」这种
 *     体验问题，格子等高等宽（网格 / 列表），条数就是最好的刻度。
 *
 * ## 为什么不用分页器
 *
 * 分页器要求用户先回答「该翻到第几页」—— 而搜图的动作是「往下看，看到就停」。
 * 分页还多出三个必须维护的状态（每页多少 / 当前第几页 / 共几页），
 * 其中「每页多少」是个纯实现细节，却摆在界面上让用户调。
 *
 * ## 三个必须遵守的细节
 *
 * 1. **筛掉结果要 reset**：否则累计的 shown 会停在旧的大数值上，新结果一进来
 *    就整屏铺开（等于没分批）。
 * 2. **total 变小时钳住 shown**：用户已经滚到第 60 条，然后改了关键词只剩 8 条，
 *    shown 若还停在 60，界面也看不出问题，但下次追加会直接跳到底。
 * 3. **哨兵始终留在文档里**：结果不足一屏时不能渲染哨兵（否则立刻触发 loadMore
 *    再补一批，白渲染）；但也不能靠 `v-if` 反复挂卸观察器 —— 这里用
 *    `hasMore` 控制是否**观察**，元素本身保留。
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";

export interface BatchRevealOptions {
  /** 结果总数（变化即视为换了一批结果）。传 getter 而不是 ref：
   *  调用方两组结果常常是不同 ref，getter 让「总数怎么算」留在一处。 */
  total: () => number;
  /** 每批显示多少条，默认 24（网格一行 6 个 × 4 行） */
  step?: number;
  /** 首屏显示多少条，默认 = step */
  initial?: number;
  /** 距视口多少像素开始追加，默认 400 */
  rootMargin?: string;
}

export function useBatchReveal(opts: BatchRevealOptions) {
  const step = opts.step ?? 24;
  const initial = opts.initial ?? step;
  const rootMargin = opts.rootMargin ?? "0px 0px 400px 0px";

  const total = computed(() => Math.max(0, opts.total() || 0));
  const shown = ref(initial);

  const hasMore = computed(() => shown.value < total.value);

  /** 当前该渲染多少条（永远不超过总数） */
  const visibleCount = computed(() => Math.min(shown.value, total.value));

  function loadMore() {
    if (!hasMore.value) return;
    shown.value = Math.min(total.value, shown.value + step);
  }

  function reset() {
    shown.value = initial;
  }

  /* 总数变小 → 把 shown 钳回总数，避免「下次追加直接跳到底」 */
  watch(total, (n) => {
    if (shown.value > n) shown.value = Math.max(initial, n);
  });

  /* ---------------- 哨兵与观察器 ---------------- */
  const sentinelEl = ref<HTMLElement | null>(null);
  let observer: IntersectionObserver | null = null;

  function stopObserving() {
    observer?.disconnect();
    observer = null;
  }

  function syncObserve() {
    const el = sentinelEl.value;
    /* 没有更多时**必须**断开：留着会一直回调，每帧都进 loadMore 的 early return */
    if (!el || !hasMore.value || typeof IntersectionObserver === "undefined") {
      stopObserving();
      return;
    }
    if (!observer) {
      observer = new IntersectionObserver(
        (entries) => {
          if (entries.some((e) => e.isIntersecting)) loadMore();
        },
        { rootMargin },
      );
    }
    observer.observe(el);
  }

  watch([sentinelEl, hasMore], syncObserve, { immediate: true, flush: "post" });

  /* 数据到底但哨兵还在视口里（不足一屏）：观察器不会再次回调，
     于是这里补一次「滚到底就继续」的检查，避免停在半截。 */
  watch(visibleCount, () => {
    void Promise.resolve().then(() => {
      const el = sentinelEl.value;
      if (!el || !hasMore.value) return;
      if (el.getBoundingClientRect().top < window.innerHeight + 400) loadMore();
    });
  });

  onBeforeUnmount(stopObserving);

  return { shown: visibleCount, hasMore, loadMore, reset, sentinelEl };
}
