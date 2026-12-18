"use client";

/**
 * AMS Lite 参数化组件（配合真实 GLB 模型使用）。
 *
 * 背景：A1 的官方 CAD（GLB）只有打印本体，不含 AMS Lite；
 * 社区也没找到比例正确的整机模型（现有 STL 是内部送料组件，
 * 归一化后 400×745×663，与真实约 400×285×400 相差太远）。
 *
 * 方案：用 three.js 参数化几何画一个示意级的 AMS Lite，叠加在 GLB 旁边。
 * 几何与联动逻辑提取自 a1-model.js（参数化兜底模型），保证两种模式下观感一致。
 * 数据联动（料卷颜色 / 换料目标槽高亮 / HMS 模块 07 故障脉冲）
 * 走公共映射（`state-mapping.js` + `use-twin-state.js`），本组件只是薄层。
 */

import { useRef } from "react";
import { useFrame } from "@react-three/fiber";
import * as THREE from "three";

import { coilStates, selectionColor } from "./state-mapping";
import { prefersReducedMotion } from "./motion";
import { useTwinState } from "./use-twin-state";

/** 料盘尺寸：外径 90 / 线材外沿 72 / 盘厚 44（与参数化模型一致） */
const COIL = { outer: 90, wire: 72, thickness: 44 };

const AMS_FRAME = "#c3c8d0";
const COIL_SIDE = "#4b5058";
const TOOL_DARK = "#3c4149";

/**
 * 4 个料盘位置 [y, z]：2 行 × 2 列，纵向拉开到盘径的 1.3 倍，
 * 避免视角上叠成一团（与参数化模型相同的取舍）。
 */
const COIL_POSITIONS = [
  [258, -118],
  [258, 118],
  [100, -118],
  [100, 118]
];

export function AmsLiteModel({ state, selectedAnchor = null, modelEntry = null }) {
  const coilRefs = useRef([]);
  // 上一帧被选中高亮涂过的材质（T3-6a）：取消选中后由下一帧 coilStates 复位
  const selPaintedRef = useRef(new Set());
  const tw = useTwinState(state);
  const placement = modelEntry?.ams ?? { position: [420, 0, -70], scale: 0.82 };

  useFrame((_, delta) => {
    // 减少动效（T3-5）：t 恒为 0 → 换料 / 故障脉冲冻结在静态相位
    const reduced = prefersReducedMotion();
    const t = reduced ? 0 : performance.now() / 1000;

    // 料卷状态：颜色 / 换料目标槽脉冲 / AMS 故障（公共映射）
    coilStates(tw, t).forEach((coil, index) => {
      const mat = coilRefs.current[index];
      if (!mat) return;
      mat.emissive.copy(coil.emissive);
      mat.emissiveIntensity = coil.intensity;
    });

    // —— 拾取选中高亮（T3-6a）：AMS 锚点选中时四个料盘叠一层蓝色
    // （写在 coilStates 每帧写入之后）；reduced-motion 时为静态高亮 ——
    const nextSel = new Set();
    if (selectedAnchor === "ams") {
      const sel = selectionColor(t, reduced);
      coilRefs.current.forEach((mat) => {
        if (!mat) return;
        mat.emissive.copy(sel);
        mat.emissiveIntensity = 1;
        nextSel.add(mat);
      });
    }
    selPaintedRef.current.forEach((mat) => {
      if (!nextSel.has(mat)) mat.emissive.setRGB(0, 0, 0);
    });
    selPaintedRef.current = nextSel;
  });

  return (
    <group position={placement.position} scale={placement.scale} userData={{ anchor: "ams" }}>
      {/* 支架立柱：放在料盘靠机器一侧，避免遮挡盘面 */}
      {[-1, 1].map((side) => (
        <mesh key={`ams-post-${side}`} position={[-70, 172, side * 166]} castShadow>
          <boxGeometry args={[22, 344, 22]} />
          <meshStandardMaterial color={AMS_FRAME} metalness={0.3} roughness={0.5} />
        </mesh>
      ))}
      {/* 立柱与料盘轴之间的横撑 */}
      {[-1, 1].map((side) => (
        <mesh key={`ams-arm-${side}`} position={[-36, 286, side * 166]}>
          <boxGeometry args={[74, 14, 14]} />
          <meshStandardMaterial color={AMS_FRAME} metalness={0.3} roughness={0.5} />
        </mesh>
      ))}
      {/* 底座 */}
      <mesh position={[-22, 6, 0]} castShadow receiveShadow>
        <boxGeometry args={[138, 14, 450]} />
        <meshStandardMaterial color={AMS_FRAME} metalness={0.25} roughness={0.55} />
      </mesh>

      {COIL_POSITIONS.map(([y, z], i) => (
        <group key={i} position={[0, y, z]} userData={{ anchor: "ams", coilIndex: i }}>
          {/* 料盘轴心（沿 x 方向） */}
          <group rotation={[0, 0, Math.PI / 2]}>
            {/* 线材 */}
            <mesh castShadow>
              <cylinderGeometry args={[COIL.wire, COIL.wire, COIL.thickness, 32]} />
              <meshStandardMaterial
                ref={(el) => {
                  coilRefs.current[i] = el;
                }}
                color={tw.trayColors[i]}
                emissive={tw.trayColors[i]}
                emissiveIntensity={0.12}
                roughness={0.68}
                metalness={0.05}
              />
            </mesh>
            {/* 两侧盘片：带孔环片，正面能露出线材，避免实心圆的"8 字形"观感 */}
            {[-1, 1].map((side) => (
              <mesh key={side} position={[0, side * (COIL.thickness / 2 + 3), 0]}>
                <ringGeometry args={[COIL.wire + 1, COIL.outer, 44]} />
                <meshStandardMaterial
                  color={COIL_SIDE}
                  metalness={0.15}
                  roughness={0.65}
                  side={THREE.DoubleSide}
                />
              </mesh>
            ))}
            {/* 中心孔 */}
            <mesh>
              <cylinderGeometry args={[20, 20, COIL.thickness + 16, 20]} />
              <meshStandardMaterial color="#2b2f36" metalness={0.4} roughness={0.6} />
            </mesh>
          </group>

          {/* 进料器（料盘上方） */}
          <mesh position={[0, COIL.outer - 8, 0]} castShadow>
            <boxGeometry args={[62, 46, 52]} />
            <meshStandardMaterial color={TOOL_DARK} metalness={0.3} roughness={0.6} />
          </mesh>
          {/* 进料齿轮（黄色） */}
          <mesh position={[0, COIL.outer - 34, 28]} rotation={[Math.PI / 2, 0, 0]}>
            <cylinderGeometry args={[9, 9, 8, 14]} />
            <meshStandardMaterial color="#f2c200" metalness={0.5} roughness={0.4} />
          </mesh>
        </group>
      ))}
    </group>
  );
}
