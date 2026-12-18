"use client";

/**
 * 标准 AMS（封闭 4 料盘）参数化外观（T5-2）。
 *
 * P1 / X1 系列常配标准 AMS，与 A1 的独立落地 AMS Lite 结构不同。
 * 这里只画识别度足够的封闭料仓 + 4 个正面料盘，颜色 / 换料 / HMS
 * 联动仍复用公共 `coilStates`，与 AMS Lite 保持同一状态语义。
 */

import { useRef } from "react";
import { useFrame } from "@react-three/fiber";
import * as THREE from "three";

import { coilStates, selectionColor } from "./state-mapping";
import { prefersReducedMotion } from "./motion";
import { useTwinState } from "./use-twin-state";

const FRAME = "#2b3039";
const TRIM = "#4a515d";
const COIL_RADIUS = 36;
const COIL_THICKNESS = 28;

export function AmsUnitModel({ state, selectedAnchor = null, modelEntry = null }) {
  const coilRefs = useRef([]);
  const tw = useTwinState(state);
  const placement = modelEntry?.ams ?? { position: [382, 0, -18], scale: 0.72 };
  const width = 368;
  const height = 220;
  const depth = 226;
  const coilX = [-126, -42, 42, 126];

  useFrame((_, delta) => {
    const reduced = prefersReducedMotion();
    const t = reduced ? 0 : performance.now() / 1000;
    const states = coilStates(tw, t);
    const selected = selectedAnchor === "ams";
    const sel = selected ? selectionColor(t, reduced) : null;
    states.forEach((coil, index) => {
      const material = coilRefs.current[index];
      if (!material) return;
      if (sel) {
        material.emissive.copy(sel);
        material.emissiveIntensity = 1;
      } else {
        material.emissive.copy(coil.emissive);
        material.emissiveIntensity = coil.intensity;
      }
    });
  });

  return (
    <group position={placement.position} scale={placement.scale} userData={{ anchor: "ams" }}>
      {/* 底座 / 顶盖 / 侧壁 / 背板，正面留空以展示 4 个料盘 */}
      <mesh position={[0, 11, 0]} castShadow receiveShadow userData={{ anchor: "ams" }}>
        <boxGeometry args={[width, 22, depth]} />
        <meshStandardMaterial color={FRAME} metalness={0.25} roughness={0.55} />
      </mesh>
      <mesh position={[0, height - 11, 0]} castShadow userData={{ anchor: "ams" }}>
        <boxGeometry args={[width, 22, depth]} />
        <meshStandardMaterial color={FRAME} metalness={0.25} roughness={0.5} />
      </mesh>
      {[-1, 1].map((side) => (
        <mesh key={side} position={[side * (width / 2 - 11), height / 2, 0]} castShadow userData={{ anchor: "ams" }}>
          <boxGeometry args={[22, height - 22, depth]} />
          <meshStandardMaterial color={TRIM} metalness={0.25} roughness={0.5} />
        </mesh>
      ))}
      <mesh position={[0, height / 2, -depth / 2 + 10]} receiveShadow userData={{ anchor: "ams" }}>
        <boxGeometry args={[width - 44, height - 40, 12]} />
        <meshStandardMaterial color={FRAME} metalness={0.18} roughness={0.7} />
      </mesh>

      {/* 4 个料盘：轴向朝前，正面看为 4 个圆 */}
      {coilX.map((x, index) => (
        <group key={index} position={[x, height / 2 + 4, -2]} userData={{ anchor: "ams", coilIndex: index }}>
          <group rotation={[Math.PI / 2, 0, 0]}>
            <mesh castShadow>
              <cylinderGeometry args={[COIL_RADIUS, COIL_RADIUS, COIL_THICKNESS, 32]} />
              <meshStandardMaterial
                ref={(el) => {
                  coilRefs.current[index] = el;
                }}
                color={tw.trayColors[index]}
                emissive={tw.trayColors[index]}
                emissiveIntensity={0.12}
                roughness={0.65}
                metalness={0.05}
              />
            </mesh>
            {[-1, 1].map((side) => (
              <mesh key={side} position={[0, side * (COIL_THICKNESS / 2 + 2), 0]}>
                <ringGeometry args={[COIL_RADIUS + 1, COIL_RADIUS + 10, 40]} />
                <meshStandardMaterial
                  color="#575e69"
                  metalness={0.18}
                  roughness={0.62}
                  side={THREE.DoubleSide}
                />
              </mesh>
            ))}
          </group>
        </group>
      ))}
    </group>
  );
}
