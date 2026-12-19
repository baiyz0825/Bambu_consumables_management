/**
 * GLB 场景归一化与运动目标换算（纯逻辑，不依赖 React / R3F）。
 *
 * 单位约定：
 * - 场景/业务层统一使用毫米（mm）；
 * - 外部 GLB 可能以米导出，`normalizeGlbRoot` 会按整机目标高度缩放到 mm；
 * - 根节点缩放后，修改子节点 local position 也会被乘以 rootScale，
 *   所以世界空间 mm 位移必须先除以 rootScale 再写回子节点。
 */

import * as THREE from "three";

function finiteNumber(value, fallback = 0) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

function anchorLabel(node) {
  return `${node?.name ?? ""} ${node?.userData?.name ?? ""}`;
}

/** 计算一组 Object3D 的世界空间包围盒；空组返回 null。 */
export function boundsOfObjects(objects) {
  const box = new THREE.Box3();
  (objects || []).forEach((obj) => {
    if (!obj) return;
    obj.updateWorldMatrix(true, false);
    box.expandByObject(obj);
  });
  return box.isEmpty() ? null : box;
}

/**
 * 归一化 GLB 根节点：按 `targetHeightMM` 缩放、底部对齐 y=0、水平居中。
 * 返回实际使用的缩放因子（GLB 原始单位 → 场景 mm）。
 */
export function normalizeGlbRoot(root, targetHeightMM) {
  if (!root) return 1;

  root.updateMatrixWorld(true);
  const rawBox = new THREE.Box3().setFromObject(root);
  if (rawBox.isEmpty()) return 1;

  const rawSize = new THREE.Vector3();
  rawBox.getSize(rawSize);
  const targetHeight = finiteNumber(targetHeightMM, 0);
  const scale = rawSize.y > 0 && targetHeight > 0 ? targetHeight / rawSize.y : 1;

  root.scale.setScalar(scale);
  root.updateMatrixWorld(true);

  const scaledBox = new THREE.Box3().setFromObject(root);
  const center = new THREE.Vector3();
  scaledBox.getCenter(center);

  root.position.x -= center.x;
  root.position.z -= center.z;
  root.position.y -= scaledBox.min.y;
  root.updateMatrixWorld(true);

  return scale;
}

/**
 * 从锚点桶中解析真实床面锚点。
 *
 * 优先使用 `buildplate` / `bed_plate` 这类薄床板节点，避免把热床下方的
 * Y 轴拖板、导轨算进打印区域中心；没有独立床板节点时才回退整组 bed 包围盒。
 */
export function resolveGlbBedAnchor(parts, geometry) {
  const G = geometry ?? {};
  const bedParts = Array.isArray(parts?.bed) ? parts.bed.filter(Boolean) : [];
  const surface = bedParts.find((obj) => /build_?plate|bed_?plate/i.test(anchorLabel(obj)));
  const chosen = surface ? [surface] : bedParts;
  const box = boundsOfObjects(chosen);

  const footprint = G.partFootprint ?? { min: 40, max: 150 };
  const fallbackSize = finiteNumber(G.buildVolume, 256) * 0.7;

  if (!box) {
    return { x: 0, y: 2, z: 0, w: fallbackSize, d: fallbackSize };
  }

  const center = new THREE.Vector3();
  const size = new THREE.Vector3();
  box.getCenter(center);
  box.getSize(size);

  const w = clamp(size.x * 0.8, footprint.min, footprint.max) || fallbackSize;
  const d = clamp(size.z * 0.8, footprint.min, footprint.max) || fallbackSize;
  return {
    x: finiteNumber(center.x),
    y: finiteNumber(box.max.y),
    z: finiteNumber(center.z),
    w,
    d
  };
}

/** 解析喷头锚点在模型默认位姿下的中心 X 与最低点 Y（喷嘴尖端参考）。 */
export function resolveGlbToolheadAnchor(parts) {
  const box = boundsOfObjects(parts?.toolhead);
  if (!box) return null;
  return {
    centerX: finiteNumber((box.min.x + box.max.x) / 2),
    tipY: finiteNumber(box.min.y)
  };
}

/**
 * 把公共 `printPose`（mm，相对床中心）换算成 GLB 子节点的本地位移。
 *
 * - 龙门 / 喷头 Y：让喷嘴尖端落在 `床面顶 + 当前层高`；
 * - 喷头 X：让喷头中心落在 `床面中心 X + printPose.toolX`；
 * - 热床 Z：`printPose.bedY` 直接作为床面位移，床与真实打印件共用同一值。
 *
 * 返回值可直接加到各部件建模初始 local position 上。
 */
export function glbMotionTargets({ pose, rootScale, bedAnchor, toolheadAnchor }) {
  const scale = Math.abs(finiteNumber(rootScale, 1)) > 1e-9 ? finiteNumber(rootScale, 1) : 1;
  const zero = {
    gantryY: 0,
    toolheadX: 0,
    toolheadY: 0,
    bedZ: finiteNumber(pose?.bedY) / scale
  };
  if (!pose || !bedAnchor || !toolheadAnchor) return zero;

  const targetTipY = finiteNumber(bedAnchor.y) + finiteNumber(pose.layerZ);
  const dyWorld = targetTipY - finiteNumber(toolheadAnchor.tipY);
  const targetHeadX = finiteNumber(bedAnchor.x) + finiteNumber(pose.toolX);
  const dxWorld = targetHeadX - finiteNumber(toolheadAnchor.centerX);

  return {
    gantryY: dyWorld / scale,
    toolheadX: dxWorld / scale,
    toolheadY: dyWorld / scale,
    bedZ: finiteNumber(pose.bedY) / scale
  };
}

/**
 * 真实打印件组的基础位置（不含动态 bedY 位移）。
 * 有 GLB 床面锚点时对齐真实床板；参数化模型沿用床面在 y=0、中心在原点。
 */
export function printedObjectPlacement(modelGeometry, bedAnchor = null) {
  const bedCenter = finiteNumber(modelGeometry?.bedCenter, 128);
  const validAnchor =
    bedAnchor &&
    ["x", "y", "z"].every((key) => Number.isFinite(Number(bedAnchor[key])));
  const anchor = validAnchor
    ? { x: Number(bedAnchor.x), y: Number(bedAnchor.y), z: Number(bedAnchor.z) }
    : { x: 0, y: 0, z: 0 };

  return {
    x: anchor.x - bedCenter,
    y: anchor.y,
    z: anchor.z + bedCenter,
    clipBaseY: anchor.y
  };
}

/** 打印件裁剪面高度：none 表示不限高（保留完整模型）。 */
export function printedClipConstant(clipBaseY, layerZ) {
  if (layerZ === null || layerZ === undefined) return 1e6;
  return finiteNumber(clipBaseY) + finiteNumber(layerZ);
}
