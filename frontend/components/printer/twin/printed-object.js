"use client";

/**
 * 真实打印件（数字孪生 T3-2）：渲染合盘产物 3MF 的实际网格。
 *
 * 数据来源：`GET /plate-merger/artifacts/{id}/geometry`（见
 * `lib/plate-merger-api.js` 的 `getArtifactGeometry`），顶点在盘面
 * 坐标系（mm，原点床角，x/y 铺开、z 向上），transform 为 build item
 * 的 4x3 行优先矩阵（前 9 个线性、后 3 个平移）。
 *
 * 坐标映射（与 a1-model / a1-glb-model 一致）：
 *   three.x = 打印 X，three.y = 打印 Z（高度），three.z = -打印 Y。
 *   组级 rotation-x = -90° 完成盘面 → 场景的变换，再平移床中心偏移。
 *
 * 逐层生长：当前层 Z 来自层索引（`layerIndex.layers[n][0]`），用
 * clipping plane（renderer.localClippingEnabled + material.clippingPlanes）
 * 把已打印层保留、其上裁掉；当前层用一片薄板高亮。
 *
 * 卸载 / 数据更新时释放 geometry 与 material，避免 WebGL 资源泄漏。
 */

import { useEffect, useMemo, useRef } from "react";
import { useFrame, useThree } from "@react-three/fiber";
import * as THREE from "three";

import { printedClipConstant, printedObjectPlacement } from "./glb-layout";
import { A1_GEOMETRY } from "./model-manifest";
import { prefersReducedMotion } from "./motion";
import { damp, normalizeTrayColor, printBedY } from "./state-mapping";
import { useTwinState } from "./use-twin-state";

/** 无耗材颜色时的中性兜底（与 AMS 槽位默认灰一致）。 */
const FALLBACK_COLOR = "#8e8e93";

/** 当前层高亮板的厚度（mm，盘面 z 方向）。 */
const HIGHLIGHT_THICKNESS = 1.2;

/**
 * geometry payload → 可渲染资源（每组一个 BufferGeometry + 材质）。
 * 顶点按后端输出原样使用（component 变换已在后端烘焙）；
 * transform（build item）转 Matrix4 应用到 mesh。
 */
function buildResources(geometry) {
  const groups = [];
  const filaments = Array.isArray(geometry?.filaments) ? geometry.filaments : [];
  const objects = Array.isArray(geometry?.objects) ? geometry.objects : [];

  for (const obj of objects) {
    const vertices = obj?.vertices;
    const triangles = obj?.triangles;
    if (!Array.isArray(vertices) || vertices.length < 3 || !Array.isArray(triangles) || triangles.length < 3) {
      continue;
    }

    const buffer = new THREE.BufferGeometry();
    const positions = new Float32Array(vertices.length);
    for (let i = 0; i < vertices.length; i += 1) {
      positions[i] = Number(vertices[i]) || 0;
    }
    buffer.setAttribute("position", new THREE.BufferAttribute(positions, 3));

    const index = new Uint32Array(triangles.length);
    for (let i = 0; i < triangles.length; i += 1) {
      index[i] = Number(triangles[i]) || 0;
    }
    buffer.setIndex(new THREE.BufferAttribute(index, 1));
    buffer.computeVertexNormals();

    // 材质颜色：对象 filament_index（0-based）→ 槽位颜色；无槽位/无色用中性灰
    const filamentIndex = obj?.filament_index === null || obj?.filament_index === undefined
      ? null
      : Number(obj.filament_index);
    const slot = Number.isFinite(filamentIndex)
      ? filaments.find((f) => Number(f?.slot) === filamentIndex + 1)
      : null;
    const color = normalizeTrayColor(slot?.color, FALLBACK_COLOR);
    const material = new THREE.MeshStandardMaterial({
      color,
      roughness: 0.72,
      metalness: 0.05,
      side: THREE.DoubleSide
    });

    // build item 变换（4x3 行优先，先线性后平移）→ Matrix4
    const t = Array.isArray(obj?.transform) ? obj.transform : null;
    const matrix = new THREE.Matrix4();
    if (t && t.length === 12) {
      const [m00, m01, m02, m10, m11, m12, m20, m21, m22, tx, ty, tz] = t;
      // 列向量约定：Matrix4.set 的每行是 (基向量, 平移分量)
      matrix.set(m00, m10, m20, tx, m01, m11, m21, ty, m02, m12, m22, tz, 0, 0, 0, 1);
    } else {
      matrix.identity();
    }

    groups.push({ buffer, material, matrix });
  }
  return groups;
}

/**
 * 真实打印件。全部资源就绪时渲染网格；无数据返回 null（由 TwinView
 * 决定回退方块的显示与「示意」标注）。
 */
export function PrintedObject({
  geometry,
  layerIndex = null,
  state = null,
  modelGeometry = A1_GEOMETRY,
  bedAnchor = null,
  plateChangeActive = false
}) {
  const tw = useTwinState(state);
  const gl = useThree((s) => s.gl);
  const clipRef = useRef(new THREE.Plane(new THREE.Vector3(0, -1, 0), 1e6));
  const clipTargetRef = useRef(null);
  const clipBaseRef = useRef(null);
  const groupRef = useRef(null);
  const bedZRef = useRef(null);

  const resources = useMemo(() => buildResources(geometry), [geometry]);
  const placement = useMemo(
    () => printedObjectPlacement(modelGeometry, bedAnchor),
    [modelGeometry, bedAnchor]
  );

  // 卸载 / 更新时释放 GPU 资源
  useEffect(() => {
    return () => {
      resources.forEach(({ buffer, material }) => {
        buffer.dispose();
        material.dispose();
      });
    };
  }, [resources]);

  // 给打印件材质挂上裁剪面（clipShadows 让阴影同步被裁，避免影子露馅）
  useEffect(() => {
    resources.forEach(({ material }) => {
      material.clippingPlanes = [clipRef.current];
      material.clipShadows = true;
      material.needsUpdate = true;
    });
    return () => {
      resources.forEach(({ material }) => {
        material.clippingPlanes = null;
        material.needsUpdate = true;
      });
    };
  }, [resources]);

  // 开启本地裁剪（仅影响带 clippingPlanes 的材质，不影响机身 GLB）
  useEffect(() => {
    if (!gl) return undefined;
    const previous = gl.localClippingEnabled;
    gl.localClippingEnabled = true;
    return () => {
      gl.localClippingEnabled = previous;
    };
  }, [gl]);

  // 目标裁剪高度（场景 y = 当前层顶 z）：层号来自实时上报，层数来自层索引
  const rows = Array.isArray(layerIndex?.layers) ? layerIndex.layers : [];
  const layer = tw.layer;
  const currentZ = useMemo(() => {
    if (rows.length === 0) return null;
    let index = null;
    if (layer !== null && layer >= 1) {
      index = Math.round(layer) - 1;
    } else if (tw.clamped > 0) {
      index = Math.round(tw.clamped * rows.length) - 1;
    }
    if (index === null) return null;
    index = Math.max(0, Math.min(rows.length - 1, index));
    const z = Number(rows[index]?.[0]);
    return Number.isFinite(z) ? z : null;
  }, [rows, layer, tw.clamped]);

  // 当前层高亮板的位置与尺寸（盘面坐标， bounds 来自后端）
  const highlight = useMemo(() => {
    if (currentZ === null || !geometry?.bounds) return null;
    const [minX, minY, minZ, maxX, maxY, maxZ] = geometry.bounds;
    if (![minX, minY, minZ, maxX, maxY, maxZ].every(Number.isFinite)) return null;
    return {
      x: (minX + maxX) / 2,
      y: (minY + maxY) / 2,
      z: currentZ,
      w: Math.max(2, maxX - minX),
      d: Math.max(2, maxY - minY)
    };
  }, [currentZ, geometry?.bounds]);

  useFrame((_, delta) => {
    const dt = Math.min(delta, 0.05);
    const t = prefersReducedMotion() ? 0 : performance.now() / 1000;
    const targetBedZ = printBedY(tw, layerIndex, t, {
      geometry: modelGeometry,
      plateChange: plateChangeActive
    });
    if (bedZRef.current === null) {
      bedZRef.current = 0;
    }
    bedZRef.current = damp(bedZRef.current, targetBedZ, 5, dt);
    if (groupRef.current) {
      groupRef.current.position.set(
        placement.x,
        placement.y,
        placement.z + bedZRef.current
      );
    }

    // 首帧、床面基准变化时直接到位，之后阻尼跟随，避免裁剪面从天而降
    const targetClip = printedClipConstant(placement.clipBaseY, currentZ);
    if (clipTargetRef.current === null || clipBaseRef.current !== placement.clipBaseY) {
      clipTargetRef.current = currentZ;
      clipBaseRef.current = placement.clipBaseY;
      clipRef.current.constant = targetClip;
    } else {
      clipTargetRef.current = currentZ;
      clipRef.current.constant = damp(clipRef.current.constant, targetClip, 8, dt);
    }
  });

  if (resources.length === 0) return null;

  return (
    <group ref={groupRef} position={[placement.x, placement.y, placement.z]}>
      <group rotation={[-Math.PI / 2, 0, 0]}>
        {resources.map(({ buffer, material, matrix }, i) => (
          <mesh
            key={i}
            geometry={buffer}
            material={material}
            matrix={matrix}
            matrixAutoUpdate={false}
            castShadow
          />
        ))}

        {/* 当前层高亮：一层薄板（不受裁剪影响，始终可见） */}
        {highlight ? (
          <mesh position={[highlight.x, highlight.y, highlight.z + HIGHLIGHT_THICKNESS / 2]}>
            <boxGeometry args={[highlight.w, highlight.d, HIGHLIGHT_THICKNESS]} />
            <meshStandardMaterial
              color="#4da3ff"
              emissive="#2f7fe8"
              emissiveIntensity={0.7}
              transparent
              opacity={0.55}
              depthWrite={false}
            />
          </mesh>
        ) : null}
      </group>
    </group>
  );
}
