"use client";

/**
 * AMS Lite 参数化回退组件（GLB 缺失或加载失败时使用）。
 *
 * T7-11 起与 ams-lite-sculta.glb 保持同一套官方 1:1 尺寸和布局：
 * - 机身 397×208×342 mm，竖直胶囊主体；
 * - 4 组料盘位 = 左右两列（X ±98.5）× 前后两排（Z ±68.75），轴线沿 Z；
 * - 顶部 2×2 送料塔、深色观察窗、橙色齿轮、黄色释放钮；
 * - 料卷颜色 / 余量径向缩放 / 换料脉冲 / HMS 07 故障 / 选中高亮与 GLB 共用
 *   `coilStates` + `selectionColor`。
 */

import { useEffect, useMemo, useRef } from "react";
import { useFrame } from "@react-three/fiber";
import * as THREE from "three";

import { coilStates, selectionColor } from "./state-mapping";
import { prefersReducedMotion } from "./motion";
import { useTwinState } from "./use-twin-state";

const BODY_COLOR = "#cfd2d6";
const PANEL_COLOR = "#b2b7be";
const FLANGE_COLOR = "#b8bdc4";
const DARK_COLOR = "#34383e";
const FEEDER_COLOR = "#30343a";
const WINDOW_COLOR = "#20242a";
const SPINE_COLOR = "#d6d9dd";
const RELEASE_COLOR = "#eab21f";
const GEAR_COLOR = "#ef7d1a";
const PTFE_COLOR = "#eceeed";

/** 与 Sculta 脚本/GLB 一致的四槽中心（Three 坐标：X 宽、Y 高、Z 前后）。 */
const COIL_POSITIONS = [
  [-98.5, 169, 68.75],
  [-98.5, 169, -68.75],
  [98.5, 169, 68.75],
  [98.5, 169, -68.75]
];

const COIL = {
  inner: 32.8,
  outer: 90.5,
  thickness: 42,
  hubOuter: 42,
  flangeOuter: 97.8
};

const FEEDER_POSITIONS = [
  [-34, 29],
  [-34, -29],
  [34, 29],
  [34, -29]
];

export function AmsLiteModel({ state, selectedAnchor = null, modelEntry = null }) {
  const coilMaterialRefs = useRef([]);
  const coilGroupRefs = useRef([]);
  const tw = useTwinState(state);
  const placement = modelEntry?.ams ?? { position: [420, 0, -70], scale: 1 };

  const coilGeometry = useMemo(() => {
    const shape = new THREE.Shape();
    shape.absarc(0, 0, COIL.outer, 0, Math.PI * 2, false);
    const hole = new THREE.Path();
    hole.absarc(0, 0, COIL.inner, 0, Math.PI * 2, true);
    shape.holes.push(hole);
    const geometry = new THREE.ExtrudeGeometry(shape, {
      depth: COIL.thickness,
      bevelEnabled: false,
      curveSegments: 48
    });
    geometry.translate(0, 0, -COIL.thickness / 2);
    return geometry;
  }, []);

  useEffect(() => () => coilGeometry.dispose(), [coilGeometry]);

  useFrame(() => {
    const reduced = prefersReducedMotion();
    const t = reduced ? 0 : performance.now() / 1000;
    const selected = selectedAnchor === "ams";
    const selection = selected ? selectionColor(t, reduced) : null;

    coilStates(tw, t).forEach((coil, index) => {
      const material = coilMaterialRefs.current[index];
      const group = coilGroupRefs.current[index];
      if (group) group.scale.set(coil.scale, coil.scale, 1);
      if (!material) return;
      material.emissive.copy(selection ?? coil.emissive);
      material.emissiveIntensity = selection ? 1 : coil.intensity;
    });
  });

  return (
    <group position={placement.position} scale={placement.scale} userData={{ anchor: "ams" }}>
      {/* 竖直胶囊机身：397×208×56mm，中心高度 169 */}
      <mesh position={[0, 169, 0]} rotation={[0, 0, Math.PI / 2]} scale={[1, 1, 56 / 208]} castShadow receiveShadow>
        <capsuleGeometry args={[104, 189, 8, 24]} />
        <meshStandardMaterial color={BODY_COLOR} metalness={0.12} roughness={0.48} />
      </mesh>

      {/* 前后下部装饰盖板 */}
      {[-30, 30].map((side) => (
        <mesh key={`panel-${side}`} position={[0, 102, side]} castShadow>
          <boxGeometry args={[74, 34, 2.4]} />
          <meshStandardMaterial color={PANEL_COLOR} metalness={0.12} roughness={0.5} />
        </mesh>
      ))}

      {/* A 字支架：中央立板 + 低矮底脚，与 GLB 的 1:1 布局一致 */}
      <mesh position={[0, 108, 33.5]} castShadow receiveShadow>
        <boxGeometry args={[76, 208, 12]} />
        <meshStandardMaterial color={DARK_COLOR} metalness={0.18} roughness={0.55} />
      </mesh>
      <mesh position={[0, 8, 33.5]} castShadow receiveShadow>
        <boxGeometry args={[324, 16, 12]} />
        <meshStandardMaterial color={DARK_COLOR} metalness={0.18} roughness={0.55} />
      </mesh>
      {[-54, 54].map((x) => (
        <mesh key={`foot-${x}`} position={[x, 7, 2]} castShadow receiveShadow>
          <boxGeometry args={[44, 14, 180]} />
          <meshStandardMaterial color={DARK_COLOR} metalness={0.18} roughness={0.55} />
        </mesh>
      ))}

      {/* 顶部送料底座 + 2×2 送料塔 + 中央白色立脊 */}
      <mesh position={[0, 278, 0]} castShadow>
        <boxGeometry args={[142, 30, 116]} />
        <meshStandardMaterial color={FEEDER_COLOR} metalness={0.16} roughness={0.48} />
      </mesh>
      <mesh position={[0, 303, 0]} castShadow>
        <boxGeometry args={[16, 66, 118]} />
        <meshStandardMaterial color={SPINE_COLOR} metalness={0.1} roughness={0.4} />
      </mesh>
      <mesh position={[0, 337.5, 0]} castShadow>
        <cylinderGeometry args={[9.5, 9.5, 8, 24]} />
        <meshStandardMaterial color={SPINE_COLOR} metalness={0.1} roughness={0.4} />
      </mesh>

      {FEEDER_POSITIONS.map(([x, z], index) => {
        const side = Math.sign(z);
        return (
          <group key={`feeder-${index}`} position={[x, 0, z]}>
            <mesh position={[0, 314, 0]} castShadow>
              <boxGeometry args={[54, 50, 50]} />
              <meshStandardMaterial color={FEEDER_COLOR} metalness={0.16} roughness={0.48} />
            </mesh>
            <mesh position={[0, 339.1, 0]} castShadow>
              <cylinderGeometry args={[18.5, 18.5, 5, 24]} />
              <meshStandardMaterial color="#3b4047" metalness={0.16} roughness={0.45} />
            </mesh>
            <mesh position={[0, 311, side * 25.3]}>
              <boxGeometry args={[34, 28, 2.6]} />
              <meshStandardMaterial color={WINDOW_COLOR} metalness={0.22} roughness={0.25} />
            </mesh>
            <mesh position={[0, 311, side * 27.1]} rotation={[Math.PI / 2, 0, 0]}>
              <cylinderGeometry args={[8, 8, 2.4, 12]} />
              <meshStandardMaterial color={GEAR_COLOR} metalness={0.42} roughness={0.34} />
            </mesh>
            <mesh position={[0, 293.5, side * 26.8]} rotation={[Math.PI / 2, 0, 0]}>
              <cylinderGeometry args={[6.2, 6.2, 4.2, 20]} />
              <meshStandardMaterial color={RELEASE_COLOR} metalness={0.15} roughness={0.35} />
            </mesh>
            <mesh position={[0, 339.8, side * 14]} rotation={[Math.PI / 3.2, 0, 0]}>
              <cylinderGeometry args={[2, 2, 28, 10]} />
              <meshStandardMaterial color={PTFE_COLOR} metalness={0} roughness={0.35} />
            </mesh>
          </group>
        );
      })}

      {/* 四个可着色线材卷：法兰/轴套固定，只有线材卷随剩余量径向缩放 */}
      {COIL_POSITIONS.map(([x, y, z], index) => (
        <group
          key={`coil-${index}`}
          position={[x, y, z]}
          userData={{ anchor: "ams", coilIndex: index }}
        >
          {[-23.5, 23.5].map((dz, side) => (
            <group key={`flange-${side}`} position={[0, 0, dz]}>
              <mesh>
                <ringGeometry args={[COIL.hubOuter, COIL.flangeOuter, 56]} />
                <meshStandardMaterial
                  color={FLANGE_COLOR}
                  metalness={0.15}
                  roughness={0.52}
                  side={THREE.DoubleSide}
                />
              </mesh>
              <mesh>
                <ringGeometry args={[29.5, COIL.hubOuter, 40]} />
                <meshStandardMaterial
                  color={FLANGE_COLOR}
                  metalness={0.15}
                  roughness={0.45}
                  side={THREE.DoubleSide}
                />
              </mesh>
            </group>
          ))}

          {/* 固定中心轴套（r=26.8..31.8） */}
          <mesh rotation={[Math.PI / 2, 0, 0]} castShadow>
            <cylinderGeometry args={[31.8, 31.8, 51.5, 32]} />
            <meshStandardMaterial color={FLANGE_COLOR} metalness={0.12} roughness={0.48} />
          </mesh>

          {/* 仅线材卷：X/Y 径向缩放，Z 盘宽保持 42mm */}
          <group
            ref={(element) => {
              coilGroupRefs.current[index] = element;
            }}
          >
            <mesh geometry={coilGeometry} castShadow receiveShadow>
              <meshStandardMaterial
                ref={(material) => {
                  coilMaterialRefs.current[index] = material;
                }}
                color={tw.trayColors[index] ?? "#8e8e93"}
                emissive={tw.trayColors[index] ?? "#8e8e93"}
                emissiveIntensity={0.12}
                roughness={0.65}
                metalness={0.05}
              />
            </mesh>
          </group>
        </group>
      ))}
    </group>
  );
}
