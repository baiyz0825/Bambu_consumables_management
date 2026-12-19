"use client";

/**
 * AMS Lite Sculta GLB（T7-6）。
 *
 * - 精确按 `coil_0..coil_3` 节点建立槽位映射，不依赖通用锚点正则；
 * - 料卷颜色 / 余量缩放 / 换料目标槽 / HMS 07 / 选中高亮复用公共 `coilStates`；
 * - 克隆场景与材质后再修改，绝不修改 `useGLTF` 全局缓存；卸载时只释放克隆材质。
 */

import { useEffect, useMemo } from "react";
import { useFrame } from "@react-three/fiber";
import { useGLTF } from "@react-three/drei";
import * as THREE from "three";

import { coilGroupTransform } from "./ams-lite-glb-core";
import { collectAmsLiteCoilGroups } from "./model-manifest";
import { prefersReducedMotion } from "./motion";
import { coilStates, selectionColor } from "./state-mapping";
import { useTwinState } from "./use-twin-state";

const DEFAULT_PLACEMENT = { position: [420, 0, -70], glbScale: 1000 };

function materialList(material) {
  if (!material) return [];
  return Array.isArray(material) ? material : [material];
}

function collectMeshMaterials(node) {
  const out = [];
  node?.traverse((child) => {
    if (!child.isMesh) return;
    materialList(child.material).forEach((mat) => {
      if (mat && !out.includes(mat)) out.push(mat);
    });
  });
  return out;
}

export function AmsLiteGlbModel({
  state,
  selectedAnchor = null,
  modelEntry = null,
  glbPath = null
}) {
  const path = glbPath ?? modelEntry?.ams?.glbPath ?? "/models/ams-lite-sculta.glb";
  const { scene } = useGLTF(path);
  const tw = useTwinState(state);
  const placement = modelEntry?.ams ?? DEFAULT_PLACEMENT;
  const glbScale = Number.isFinite(Number(placement.glbScale)) ? Number(placement.glbScale) : 1;

  const prepared = useMemo(() => {
    const root = scene.clone(true);
    const clonedMaterials = new Set();

    root.traverse((node) => {
      if (!node.isMesh) return;
      node.castShadow = true;
      node.receiveShadow = true;

      const wasArray = Array.isArray(node.material);
      const copies = materialList(node.material).map((mat) => {
        if (!mat) return mat;
        const copy = mat.clone();
        clonedMaterials.add(copy);
        return copy;
      });
      node.material = wasArray ? copies : copies[0];
    });

    // 场景内的 ams 根节点统一归 ams 锚点；具体料卷再附加 coilIndex。
    root.traverse((node) => {
      if (node.name === "ams") node.userData.anchor = "ams";
    });
    const groups = collectAmsLiteCoilGroups(root);
    root.updateMatrixWorld(true);

    const coils = groups.map((group, index) => {
      if (!group) return null;
      group.userData.anchor = "ams";
      group.userData.coilIndex = index;
      group.traverse((node) => {
        if (!node.isMesh) return;
        node.userData.anchor = "ams";
        node.userData.coilIndex = index;
      });

      const box = new THREE.Box3().setFromObject(group);
      const center = box.getCenter(new THREE.Vector3());
      if (group.parent && typeof group.parent.worldToLocal === "function") {
        group.parent.worldToLocal(center);
      }

      return {
        group,
        basePosition: { x: group.position.x, y: group.position.y, z: group.position.z },
        baseScale: { x: group.scale.x, y: group.scale.y, z: group.scale.z },
        center: { x: center.x, y: center.y, z: center.z },
        materials: collectMeshMaterials(group)
      };
    });

    return { root, coils, clonedMaterials: [...clonedMaterials] };
  }, [scene]);

  useEffect(() => {
    return () => {
      prepared.clonedMaterials.forEach((mat) => mat.dispose());
    };
  }, [prepared]);

  useFrame(() => {
    const reduced = prefersReducedMotion();
    const t = reduced ? 0 : performance.now() / 1000;
    const states = coilStates(tw, t);
    const selected = selectedAnchor === "ams";
    const sel = selected ? selectionColor(t, reduced) : null;

    states.forEach((coil, index) => {
      const item = prepared.coils[index];
      if (!item) return;

      const transform = coilGroupTransform(
        item.basePosition,
        item.baseScale,
        item.center,
        coil.scale
      );
      item.group.position.set(
        transform.position.x,
        transform.position.y,
        transform.position.z
      );
      item.group.scale.set(transform.scale.x, transform.scale.y, transform.scale.z);

      const color = tw.trayColors[index] ?? "#8e8e93";
      item.materials.forEach((mat) => {
        if (mat.color) mat.color.set(color);
        if (!mat.emissive) return;
        if (sel) {
          mat.emissive.copy(sel);
          mat.emissiveIntensity = 1;
        } else {
          mat.emissive.copy(coil.emissive);
          mat.emissiveIntensity = coil.intensity;
        }
      });
    });
  });

  return (
    <group position={placement.position} scale={glbScale} userData={{ anchor: "ams" }}>
      <primitive object={prepared.root} />
    </group>
  );
}
