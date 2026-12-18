"use client";

/**
 * 动效偏好（T3-5 健壮性）：`prefers-reduced-motion` 检测。
 *
 * CSS 动画（animate-pulse / animate-ping 等）已由 `globals.css` 的全局
 * `@media (prefers-reduced-motion: reduce)` 规则统一压成瞬时；
 * 这里补的是 **JS / three.js 驱动的持续动画**（风扇旋转、HMS 红色脉冲、
 * 层内扫描），它们不受 CSS 规则影响，需要组件在 useFrame 里主动降级。
 *
 * 模块级缓存 + 监听变化：useFrame 每帧调用时只读一个布尔值，
 * 不重复创建 MediaQueryList。
 */

const QUERY = "(prefers-reduced-motion: reduce)";

let cached = null;

function bindListener(mql) {
  try {
    const onChange = (event) => {
      cached = Boolean(event.matches);
    };
    if (typeof mql.addEventListener === "function") {
      mql.addEventListener("change", onChange);
    } else if (typeof mql.addListener === "function") {
      mql.addListener(onChange); // 旧版 Safari
    }
  } catch {
    // 监听失败不影响降级判断本身
  }
}

/**
 * 用户是否要求减少动效。SSR / 无 matchMedia 环境返回 false（不降级）。
 * 检测到 `prefers-reduced-motion: reduce` 时：
 * - 风扇停止旋转；
 * - HMS / 换料脉冲取固定相位（仍有红色高亮，但不呼吸）；
 * - 层内扫描冻结在起点（喷头静止，位置仍是合法估算位）。
 */
export function prefersReducedMotion() {
  if (typeof window === "undefined") return false;
  if (cached === null) {
    try {
      const mql = window.matchMedia(QUERY);
      cached = Boolean(mql.matches);
      bindListener(mql);
    } catch {
      cached = false;
    }
  }
  return cached;
}
