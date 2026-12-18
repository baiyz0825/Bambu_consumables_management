"use client";

/**
 * WebGL 可用性探测（T3-5 健壮性）。
 *
 * 属于比 `model-boundary.js`（GLB 文件加载失败）更早的一层：
 * WebGL context 创建不出来时 R3F `<Canvas>` 首帧就会抛错，错误边界
 * 无法覆盖初始化路径，因此在渲染 Canvas 之前先同步探测。
 *
 * 结果做模块级缓存：无头浏览器 / 禁用 GPU 的远程桌面里反复创建
 * context 开销不小，一次探测即可（会话内硬件能力不会变）。
 */

let cached = null;

export function webglSupported() {
  if (typeof window === "undefined") return false;
  if (cached !== null) return cached;

  try {
    const canvas = document.createElement("canvas");
    const gl =
      canvas.getContext("webgl2") ||
      canvas.getContext("webgl") ||
      canvas.getContext("experimental-webgl");
    cached = Boolean(gl);
  } catch {
    cached = false;
  }
  return cached;
}
