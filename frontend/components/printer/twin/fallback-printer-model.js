"use client";

/**
 * 多机型参数化回退模型（T5-2）。
 *
 * 当某机型的 GLB 缺失或加载失败时使用。与 A1Model 的精细外观不同，这里只
 * 保留识别度足够的机架结构（悬臂 / 开放龙门 / 封闭机箱），但几何尺寸、
 * 构建体积、床中心与待机位全部读取机型 registry，因此位姿和真实打印件
 * 裁剪仍与 GLB 模式共用同一套坐标契约。
 */

import { useRef } from "react";
import { useFrame } from "@react-three/fiber";

import { A1_GEOMETRY } from "./model-manifest";
import {
  damp,
  heatColor,
  hmsPulse,
  printPose,
  resolveHmsAnchors,
  selectionColor
} from "./state-mapping";
import { prefersReducedMotion } from "./motion";
import { useTwinState } from "./use-twin-state";

const COLORS = {
  lightBody: "#e5e8ed",
  lightPost: "#c4cad3",
  darkBody: "#252a33",
  darkPost: "#343b46",
  beam: "#8c95a3",
  bedFrame: "#25282e",
  bedPlate: "#16191d",
  tool: "#eef1f5",
  toolDark: "#353b45",
  screen: "#0a0c0f",
  nozzle: "#9299a3",
  accent: "#0071e3"
};

export function FallbackPrinterModel({
  state,
  layerIndex = null,
  hidePart = false,
  plateChangeActive = false,
  selectedAnchor = null,
  modelEntry = null
}) {
  const G = modelEntry?.geometry ?? A1_GEOMETRY;
  const layout = modelEntry?.layout ?? "gantry";
  const tw = useTwinState(state);

  const gantryRef = useRef(null);
  const toolRef = useRef(null);
  const bedRef = useRef(null);
  const partRef = useRef(null);
  const lampRef = useRef(null);

  const baseMatRef = useRef(null);
  const columnMats = useRef([]);
  const beamMatRef = useRef(null);
  const toolMatRef = useRef(null);
  const nozzleMatRef = useRef(null);
  const bedMatRef = useRef(null);
  const screenMatRef = useRef(null);
  const partHRef = useRef(0);

  // 外形尺寸以 registry 为准，参数化几何只做结构示意。
  const baseW = G.bodyWidthMM ?? G.buildVolume * 1.6;
  const baseD = G.bodyDepthMM ?? G.buildVolume * 1.5;
  const baseH = Math.max(28, G.printerHeightMM * 0.11);
  const baseTop = -22;
  const postW = Math.max(26, baseW * 0.1);
  const postD = Math.max(26, baseD * 0.11);
  const beamH = Math.max(24, G.buildVolume * 0.1);
  const beamD = Math.max(26, baseD * 0.1);
  const toolW = Math.max(54, G.buildVolume * 0.27);
  const toolH = Math.max(68, G.buildVolume * 0.34);
  const toolD = Math.max(44, G.buildVolume * 0.21);
  const nozzleLen = Math.max(18, toolH * 0.36);
  const gantryOffset = beamH / 2 + toolH + nozzleLen;
  const bedFrameSize = G.buildVolume * 1.1;
  const beamW = layout === "enclosed" ? Math.max(80, baseW - postW * 2) : Math.max(80, baseW * 0.9);
  const postX =
    layout === "cantilever" ? baseW * 0.38 : layout === "enclosed" ? (baseW - postW) / 2 : baseW * 0.4;
  const postZ = layout === "enclosed" ? -baseD * 0.35 : -baseD * 0.36;
  const beamX = layout === "cantilever" ? postX - postW / 2 - beamW / 2 : 0;
  const toolZ = layout === "enclosed" ? beamD / 2 + toolD / 2 : beamD / 2 + toolD * 0.38;

  const lightBody = modelEntry?.id !== "x1";
  const bodyColor = lightBody ? COLORS.lightBody : COLORS.darkBody;
  const postColor = lightBody ? COLORS.lightPost : COLORS.darkPost;

  // 打印件投影沿用层索引总 bbox，并夹到机型允许的 footprint 范围。
  const bbox = layerIndex?.bbox;
  const partW = bbox
    ? Math.max(G.partFootprint.min, Math.min(G.partFootprint.max, bbox[1] - bbox[0]))
    : G.buildVolume * 0.5;
  const partD = bbox
    ? Math.max(G.partFootprint.min, Math.min(G.partFootprint.max, bbox[3] - bbox[2]))
    : G.buildVolume * 0.5;

  useFrame((_, delta) => {
    const dt = Math.min(delta, 0.05);
    const reduced = prefersReducedMotion();
    const t = reduced ? 0 : performance.now() / 1000;
    const pose = printPose(tw, layerIndex, t, {
      plateChange: plateChangeActive,
      geometry: G
    });

    if (gantryRef.current) {
      gantryRef.current.position.y = damp(
        gantryRef.current.position.y,
        pose.layerZ + gantryOffset,
        6,
        dt
      );
    }
    if (toolRef.current) {
      toolRef.current.position.x = damp(toolRef.current.position.x, pose.toolX, 7, dt);
    }
    if (bedRef.current) {
      bedRef.current.position.z = damp(bedRef.current.position.z, pose.bedY, 5, dt);
    }
    if (partRef.current) {
      const h = damp(partHRef.current, pose.partH, 5, dt);
      partHRef.current = h;
      const scaleY = Math.max(0.001, h / G.partBlockHeight);
      partRef.current.scale.y = scaleY;
      partRef.current.position.y = (G.partBlockHeight * scaleY) / 2;
    }
    if (lampRef.current) {
      lampRef.current.intensity = damp(lampRef.current.intensity, tw.lightOn ? 1.1 : 0, 8, dt);
    }

    const nozzleHeat = heatColor(tw.nozzleTemp);
    const bedHeat = heatColor(tw.bedTemp * 0.85);
    const hms = resolveHmsAnchors(tw.hms);
    const pulse = hmsPulse(tw.hms.count, t);

    const paintHeat = (material, color, intensity, anchor) => {
      if (!material) return;
      material.emissive.copy(color).multiplyScalar(intensity);
      if (pulse > 0 && (hms.wholeMachine || hms.anchors.has(anchor))) {
        material.emissive.setRGB(pulse, 0, 0);
      }
    };
    const paintError = (material, anchor) => {
      if (!material) return;
      if (pulse > 0 && (hms.wholeMachine || hms.anchors.has(anchor))) {
        material.emissive.setRGB(pulse, 0, 0);
      } else {
        material.emissive.setRGB(0, 0, 0);
      }
    };

    paintHeat(nozzleMatRef.current, nozzleHeat, 0.3, "toolhead");
    paintHeat(toolMatRef.current, nozzleHeat, 0.08, "toolhead");
    paintHeat(bedMatRef.current, bedHeat, 0.15, "bed");
    paintError(beamMatRef.current, "gantry");
    columnMats.current.forEach((material) => paintError(material, "gantry"));
    if (screenMatRef.current) {
      screenMatRef.current.emissive.setRGB(0.06, 0.16, 0.28);
      if (pulse > 0 && (hms.wholeMachine || hms.anchors.has("screen"))) {
        screenMatRef.current.emissive.setRGB(pulse, 0, 0);
      }
    }
    paintError(baseMatRef.current, "screen");

    if (selectedAnchor) {
      const sel = selectionColor(t, reduced);
      const selected = {
        toolhead: [toolMatRef.current, nozzleMatRef.current],
        gantry: [beamMatRef.current, ...columnMats.current],
        bed: [bedMatRef.current],
        screen: [screenMatRef.current]
      }[selectedAnchor];
      (selected ?? []).forEach((material) => {
        if (!material) return;
        material.emissive.copy(sel);
        material.emissiveIntensity = 1;
      });
    }
  });

  const postHeight = G.printerHeightMM - baseTop;
  const postY = (G.printerHeightMM + baseTop) / 2;
  const screenW = Math.max(48, G.buildVolume * 0.25);
  const screenH = Math.max(32, G.buildVolume * 0.18);
  const screenY = baseTop + screenH / 2;

  return (
    <group>
      {/* 底座 */}
      <mesh position={[0, baseTop - baseH / 2, 0]} castShadow receiveShadow>
        <boxGeometry args={[baseW, baseH, baseD]} />
        <meshStandardMaterial ref={baseMatRef} color={bodyColor} metalness={0.2} roughness={0.58} />
      </mesh>
      <mesh position={[0, baseTop - baseH + 8, baseD / 2 + 1]}>
        <boxGeometry args={[baseW * 0.82, 5, 3]} />
        <meshStandardMaterial color={COLORS.accent} emissive={COLORS.accent} emissiveIntensity={0.45} />
      </mesh>

      {/* 机身框架：悬臂（A1 mini）/ 双立柱开放龙门 / 封闭机箱 */}
      {layout === "cantilever" ? (
        <mesh
          position={[postX, postY, postZ]}
          castShadow
          userData={{ anchor: "gantry" }}
        >
          <boxGeometry args={[postW, postHeight, postD]} />
          <meshStandardMaterial
            ref={(el) => {
              columnMats.current[0] = el;
            }}
            color={postColor}
            metalness={0.38}
            roughness={0.42}
          />
        </mesh>
      ) : (
        [-1, 1].map((side) => (
          <mesh
            key={`post-${side}`}
            position={[side * postX, postY, postZ]}
            castShadow
            userData={{ anchor: "gantry" }}
          >
            <boxGeometry
              args={[
                layout === "enclosed" ? postW : postW * 0.85,
                postHeight,
                layout === "enclosed" ? baseD * 0.82 : postD
              ]}
            />
            <meshStandardMaterial
              ref={(el) => {
                columnMats.current[side === -1 ? 0 : 1] = el;
              }}
              color={postColor}
              metalness={0.38}
              roughness={0.42}
            />
          </mesh>
        ))
      )}
      {layout === "enclosed" ? (
        <>
          <mesh
            position={[0, G.printerHeightMM - baseH * 0.28, 0]}
            castShadow
            userData={{ anchor: "gantry" }}
          >
            <boxGeometry args={[baseW, baseH * 0.56, baseD]} />
            <meshStandardMaterial color={bodyColor} metalness={0.22} roughness={0.5} />
          </mesh>
          <mesh position={[0, postY, -baseD * 0.42]} receiveShadow userData={{ anchor: "gantry" }}>
            <boxGeometry args={[baseW - postW * 1.6, postHeight * 0.94, 16]} />
            <meshStandardMaterial color={bodyColor} metalness={0.15} roughness={0.68} />
          </mesh>
        </>
      ) : null}

      {/* 屏幕 */}
      <group position={[baseW * 0.3, screenY, baseD * 0.47]} userData={{ anchor: "screen" }}>
        <mesh castShadow>
          <boxGeometry args={[screenW, screenH, 8]} />
          <meshStandardMaterial color="#d5d9df" metalness={0.2} roughness={0.5} />
        </mesh>
        <mesh position={[0, 0, 4.6]}>
          <boxGeometry args={[screenW * 0.86, screenH * 0.78, 1.2]} />
          <meshStandardMaterial
            ref={screenMatRef}
            color={COLORS.screen}
            emissive="#164066"
            emissiveIntensity={0.8}
          />
        </mesh>
      </group>

      {/* 热床 */}
      <group ref={bedRef} position={[0, 0, 0]} userData={{ anchor: "bed" }}>
        <mesh position={[0, -15, 0]} castShadow receiveShadow>
          <boxGeometry args={[bedFrameSize, 18, bedFrameSize]} />
          <meshStandardMaterial color={COLORS.bedFrame} metalness={0.32} roughness={0.62} />
        </mesh>
        <mesh position={[0, -4, 0]} receiveShadow>
          <boxGeometry args={[G.buildVolume, 8, G.buildVolume]} />
          <meshStandardMaterial ref={bedMatRef} color={COLORS.bedPlate} metalness={0.22} roughness={0.86} />
        </mesh>
        {hidePart ? null : (
          <mesh ref={partRef} position={[0, 0, 0]} scale={[1, 0.001, 1]} castShadow>
            <boxGeometry args={[partW, G.partBlockHeight, partD]} />
            <meshStandardMaterial
              color={tw.trayColors[tw.activeTray] ?? tw.trayColors[0]}
              roughness={0.72}
              metalness={0.05}
              transparent
              opacity={0.94}
            />
          </mesh>
        )}
      </group>

      {/* 可动龙门 + 喷头 */}
      <group
        ref={gantryRef}
        position={[0, 40 + gantryOffset, postZ]}
        userData={{ anchor: "gantry" }}
      >
        <mesh position={[beamX, 0, 0]} castShadow>
          <boxGeometry args={[beamW, beamH, beamD]} />
          <meshStandardMaterial ref={beamMatRef} color={COLORS.beam} metalness={0.46} roughness={0.38} />
        </mesh>
        <group ref={toolRef} position={[0, -beamH / 2 - toolH / 2, toolZ]} userData={{ anchor: "toolhead" }}>
          <mesh castShadow>
            <boxGeometry args={[toolW, toolH, toolD]} />
            <meshStandardMaterial ref={toolMatRef} color={COLORS.tool} metalness={0.18} roughness={0.5} />
          </mesh>
          <mesh position={[0, 0, toolD / 2 + 1]}>
            <boxGeometry args={[toolW * 0.68, toolH * 0.5, 3]} />
            <meshStandardMaterial color={COLORS.toolDark} metalness={0.28} roughness={0.6} />
          </mesh>
          <mesh position={[0, -toolH / 2 - nozzleLen / 2, 0]} castShadow>
            <coneGeometry args={[Math.max(5, toolW * 0.1), nozzleLen, 16]} />
            <meshStandardMaterial ref={nozzleMatRef} color={COLORS.nozzle} metalness={0.75} roughness={0.3} />
          </mesh>
        </group>
      </group>

      <pointLight
        ref={lampRef}
        position={[0, G.printerHeightMM * 0.8, baseD * 0.15]}
        color="#ffffff"
        intensity={0}
        distance={G.printerHeightMM * 3}
        decay={1.5}
      />
    </group>
  );
}
