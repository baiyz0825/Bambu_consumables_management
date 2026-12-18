/**
 * AMS Lite GLB 的纯几何辅助（不依赖 React / three.js，供组件与单测共用）。
 *
 * Sculta 导出的料卷是沿 X 轴旋转的环，径向位于 Y/Z 平面。余量缩放需要以
 * 料卷包围盒中心为锚点，而不是节点原点（`pivot("base")` 在环底）。
 */

/**
 * 计算绕中心按 Y/Z 缩放后的节点变换。
 *
 * @param {{x:number,y:number,z:number}} basePosition 节点原始局部位置
 * @param {{x:number,y:number,z:number}} baseScale 节点原始缩放
 * @param {{x:number,y:number,z:number}} center 包围盒中心（父节点局部坐标）
 * @param {number} factor 径向缩放系数（1 为原始尺寸）
 * @returns {{position:{x:number,y:number,z:number}, scale:{x:number,y:number,z:number}}}
 */
export function coilGroupTransform(basePosition, baseScale, center, factor) {
  const f = Number.isFinite(factor) && factor > 0 ? factor : 1;
  return {
    position: {
      x: basePosition.x,
      y: center.y + (basePosition.y - center.y) * f,
      z: center.z + (basePosition.z - center.z) * f
    },
    scale: {
      x: baseScale.x,
      y: baseScale.y * f,
      z: baseScale.z * f
    }
  };
}
