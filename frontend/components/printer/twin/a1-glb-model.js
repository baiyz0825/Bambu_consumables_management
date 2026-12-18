"use client";

/**
 * 使用真实 CAD 模型（GLB）渲染 A1 孪生体。
 *
 * 模型来源：Bambu A1 官方结构 CAD（STEP）→ cascadio 转 GLB，
 * 保留 25 个装配部件（Toolhead / X axis / heatbed / frame …）。
 *
 * 分工：
 * - 本组件：外观来自真实建模，负责"像不像"；
 * - 数据联动：温度色 / 层位姿 / AMS / HMS 全部走公共映射
 *   （`state-mapping.js` + `use-twin-state.js`），本组件只实现
 *   「把语义值应用到 GLB 部件」的薄层——锚点归类规则在
 *   `model-manifest.js`（与参数化模型共享同一契约）。
 *
 * GLB 特有处理：
 * - **位移**：按锚点识别到的部件做增量位移（有零点，避免中途打开页面瞬移）
 * - **打印件**：GLB 里没有"正在打印的物体"，额外渲染一个随层生长的方块
 * - **故障**：按 HMS 模块号定位锚点红色脉冲（03→龙门/喷头、05→屏幕、
 *   07→AMS、其余→整机）；映射表与解析在 `state-mapping.js`
 */

import { useEffect, useMemo, useRef } from "react";
import { useFrame } from "@react-three/fiber";
import { useGLTF } from "@react-three/drei";
import * as THREE from "three";

import { ANCHOR_KEYS, A1_GEOMETRY, collectAnchorParts } from "./model-manifest";
import { damp, heatColor, hmsPulse, printPose, resolveHmsAnchors, selectionColor } from "./state-mapping";
import { prefersReducedMotion } from "./motion";
import { useTwinState } from "./use-twin-state";

/** 锚点部件列表 → 带 emissive 的材质列表（HMS 脉冲 / 温度变色共用）。 */
function collectEmissiveMaterials(list) {
  const out = [];
  (list || []).forEach((obj) =>
    obj.traverse((n) => {
      if (!n.isMesh || !n.material) return;
      const arr = Array.isArray(n.material) ? n.material : [n.material];
      arr.forEach((m) => {
        if (m && m.emissive) out.push(m);
      });
    })
  );
  return out;
}

export function A1GlbModel({
  state,
  layerIndex = null,
  hidePart = false,
  plateChangeActive = false,
  selectedAnchor = null,
  modelEntry = null
}) {
  const G = modelEntry?.geometry ?? A1_GEOMETRY;
  const glbPath = modelEntry?.glbPath ?? "/models/a1.glb";
  const { scene } = useGLTF(glbPath);
  const tw = useTwinState(state);

  // 归一化 + 材质克隆（避免改一个部件的颜色影响全部）
  const root = useMemo(() => {
    const clone = scene.clone(true);

    clone.traverse((node) => {
      if (!node.isMesh) return;
      node.castShadow = true;
      node.receiveShadow = true;

      const isArray = Array.isArray(node.material);
      node.material = isArray ? node.material.map((m) => m.clone()) : node.material.clone();

      const list = Array.isArray(node.material) ? node.material : [node.material];
      list.forEach((mat) => {
        if (!mat) return;
        if ("metalness" in mat) mat.metalness = Math.min(Number(mat.metalness) || 0, 0.35);
        if ("roughness" in mat) mat.roughness = Math.max(Number(mat.roughness) || 0.5, 0.45);
        mat.needsUpdate = true;
      });
    });

    const box = new THREE.Box3().setFromObject(clone);
    const size = new THREE.Vector3();
    box.getSize(size);

    const scale = size.y > 0 ? G.printerHeightMM / size.y : 1;
    clone.scale.setScalar(scale);

    const scaled = new THREE.Box3().setFromObject(clone);
    const center = new THREE.Vector3();
    scaled.getCenter(center);

    clone.position.x -= center.x;
    clone.position.z -= center.z;
    clone.position.y -= scaled.min.y;

    return clone;
  }, [scene, G]);

  // 克隆出来的材质列表（T3-7c）：仅在卸载时释放——scene（含几何与纹理）
  // 是 useGLTF 的全局缓存，绝不能 dispose；克隆材质是每次挂载新建的，
  // 不释放会在反复挂载/卸载后累积 WebGL 程序与 uniform 资源。
  const clonedMaterials = useMemo(() => {
    const out = [];
    root.traverse((node) => {
      if (!node.isMesh || !node.material) return;
      const list = Array.isArray(node.material) ? node.material : [node.material];
      list.forEach((mat) => {
        if (mat && !out.includes(mat)) out.push(mat);
      });
    });
    return out;
  }, [root]);

  useEffect(() => {
    // Material.dispose() 只释放材质自身的 GPU 资源，不会动它引用的纹理
    // （纹理归 useGLTF 缓存所有），因此这里对共享纹理是安全的。
    return () => {
      clonedMaterials.forEach((mat) => mat.dispose());
    };
  }, [clonedMaterials]);

  // 锚点归类（契约见 model-manifest.js）
  const parts = useMemo(() => collectAnchorParts(root), [root]);

  // 给锚点部件打 userData.anchor 标记（T3-6a）：raycast 命中子网格后
  // 沿父链在 `picking.anchorFromObject` 里读这个标记，优先级高于节点名归类
  useEffect(() => {
    ANCHOR_KEYS.forEach((key) => {
      parts[key].forEach((obj) => {
        obj.userData.anchor = key;
      });
    });
  }, [parts]);

  // 上一帧被选中高亮涂过的材质：取消选中后要复位（选中色写在
  // 温度 / HMS 每帧写入之后，覆盖这些材质的常规 emissive）
  const selPaintedRef = useRef(new Set());

  // 记录初始位移
  const initial = useMemo(() => {
    const map = new Map();
    Object.values(parts).forEach((list) =>
      list.forEach((obj) => {
        if (!map.has(obj)) map.set(obj, { x: obj.position.x, y: obj.position.y, z: obj.position.z });
      })
    );
    return map;
  }, [parts]);

  // 收集需要变色的材质：按锚点分桶（温度色 + HMS 按模块脉冲共用一套）
  const anchorMaterials = useMemo(() => {
    const out = {};
    ANCHOR_KEYS.forEach((key) => {
      out[key] = collectEmissiveMaterials(parts[key]);
    });
    return out;
  }, [parts]);

  // 热床位置（世界坐标），用于放打印件
  const bedInfo = useMemo(() => {
    if (parts.bed.length === 0) {
      const fallback = G.buildVolume * 0.7;
      return { x: 0, y: 2, z: 0, w: fallback, d: fallback };
    }
    const box = new THREE.Box3();
    parts.bed.forEach((o) => box.expandByObject(o));
    const center = new THREE.Vector3();
    const size = new THREE.Vector3();
    box.getCenter(center);
    box.getSize(size);
    return {
      x: center.x,
      y: box.max.y,
      z: center.z,
      w: Math.min(G.partFootprint.max, Math.max(G.partFootprint.min, size.x * 0.8)) || G.buildVolume * 0.7,
      d: Math.min(G.partFootprint.max, Math.max(G.partFootprint.min, size.z * 0.8)) || G.buildVolume * 0.7
    };
  }, [parts, G]);

  const partRef = useRef(null);
  const partHRef = useRef(0);
  const zeroY = useRef(null);
  const zeroBedY = useRef(null);
  // 上一帧被 HMS 红色脉冲涂过的材质：故障清除后要复位成黑，避免残留红色
  const hmsPaintedRef = useRef(new Set());

  useFrame((_, delta) => {
    const dt = Math.min(delta, 0.05);
    // 减少动效（T3-5）：t 恒为 0 → 扫描 / 脉冲冻结在合法静态相位
    const reduced = prefersReducedMotion();
    const t = reduced ? 0 : performance.now() / 1000;

    // —— 层进度 → 位姿（公共映射；换盘层时喷头示意移向 AMS 侧）——
    const pose = printPose(tw, layerIndex, t, {
      plateChange: plateChangeActive,
      geometry: G
    });

    // GLB 部件有建模零位：以首帧目标为零点做增量位移，避免瞬移
    if (zeroY.current === null) zeroY.current = pose.layerZ;
    if (zeroBedY.current === null) zeroBedY.current = pose.bedY;

    const dy = pose.layerZ - zeroY.current;
    const dx = pose.toolX;
    const dBedY = pose.bedY - zeroBedY.current;

    [...parts.gantry, ...parts.toolhead].forEach((obj) => {
      const base = initial.get(obj);
      if (!base) return;
      obj.position.y = damp(obj.position.y, base.y + dy, 6, dt);
    });

    parts.toolhead.forEach((obj) => {
      const base = initial.get(obj);
      if (!base) return;
      obj.position.x = damp(obj.position.x, base.x + dx, 7, dt);
    });

    parts.bed.forEach((obj) => {
      const base = initial.get(obj);
      if (!base) return;
      obj.position.z = damp(obj.position.z, base.z + dBedY, 5, dt);
    });

    // 打印件：随层生长，并跟随床移动
    if (partRef.current) {
      const h = damp(partHRef.current, pose.partH, 5, dt);
      partHRef.current = h;
      const scaleY = Math.max(0.001, h / G.partBlockHeight);
      partRef.current.scale.y = scaleY;
      partRef.current.position.y = bedInfo.y + (G.partBlockHeight * scaleY) / 2;
      partRef.current.position.z = bedInfo.z + dBedY;
    }

    // —— 温度 → emissive（公共映射 heatColor，GLB 只写 emissive，不动基色）——
    const nozzleHeat = heatColor(tw.nozzleTemp);
    anchorMaterials.toolhead.forEach((m) => m.emissive.copy(nozzleHeat).multiplyScalar(0.3));

    // 热床是黑色 PEI 板，视觉上只该"微微发暖"
    const bedHeat = heatColor(tw.bedTemp * 0.85);
    anchorMaterials.bed.forEach((m) => m.emissive.copy(bedHeat).multiplyScalar(0.25));

    // —— HMS 故障：GLB 按模块号定位锚点（T3-5，公共映射 resolveHmsAnchors）——
    // 03 运动 → 龙门/喷头；05 主板 → 屏幕；07 AMS → 料仓（叠加层 AmsLiteModel 负责）；
    // 0C / 18 / 未知模块 → 整机脉冲。故障清除时把上一帧涂红的材质复位。
    const pulse = hmsPulse(tw.hms.count, t);
    const { anchors, wholeMachine } = resolveHmsAnchors(tw.hms);
    const painted = hmsPaintedRef.current;
    const nextPainted = new Set();
    ANCHOR_KEYS.forEach((key) => {
      const active = pulse > 0 && (wholeMachine || anchors.has(key));
      if (!active) return;
      // 喷头/热床的温度色每帧都会重写 emissive，红色残留会被自然覆盖，
      // 无需进入复位集合（复位只针对没有每帧写入方的锚点）
      const heatCovered = key === "toolhead" || key === "bed";
      anchorMaterials[key].forEach((m) => {
        m.emissive.setRGB(pulse, 0, 0);
        if (!heatCovered) nextPainted.add(m);
      });
    });
    painted.forEach((m) => {
      if (!nextPainted.has(m)) m.emissive.setRGB(0, 0, 0);
    });
    hmsPaintedRef.current = nextPainted;

    // —— 拾取选中高亮（T3-6a）：复用上面的锚点材质分桶路径，只是换蓝
    // 色写入（写在温度 / HMS 之后，选中色优先展示）；reduced-motion 时
    // selectionColor 返回恒定亮度（静态高亮，拾取仍可用）——
    const nextSel = new Set();
    if (selectedAnchor && anchorMaterials[selectedAnchor]) {
      const sel = selectionColor(t, reduced);
      anchorMaterials[selectedAnchor].forEach((m) => {
        m.emissive.copy(sel);
        nextSel.add(m);
      });
    }
    selPaintedRef.current.forEach((m) => {
      if (!nextSel.has(m)) m.emissive.setRGB(0, 0, 0);
    });
    selPaintedRef.current = nextSel;
  });

  return (
    <group>
      <primitive object={root} />
      {/* 打印件：随层生长（有真实几何时由 PrintedObject 接管，此处隐藏） */}
      {hidePart ? null : (
        <mesh ref={partRef} position={[bedInfo.x, bedInfo.y, bedInfo.z]} scale={[1, 0.001, 1]} castShadow>
          <boxGeometry args={[bedInfo.w, G.partBlockHeight, bedInfo.d]} />
          <meshStandardMaterial color={tw.partColor} roughness={0.72} metalness={0.05} />
        </mesh>
      )}
    </group>
  );
}
