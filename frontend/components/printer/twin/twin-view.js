"use client";

/**
 * 数字孪生视图容器。
 *
 * 必须在父组件用 `next/dynamic({ ssr: false })` 引入：
 * Three.js 依赖 WebGL 与 window，服务端渲染会直接报错。
 *
 * 模型选择（经 `model-manifest.js` 的机型注册表）：
 * - `printerModel`（printer.model）→ 模型条目；未知机型回退默认 a1；
 * - 若条目的 GLB 存在 → 用真实建模（外观准确）
 * - 否则回退到该条目的参数化模型（结构正确、可驱动，但外观朴素）
 *
 * 本文件只做「注册表数据 → 组件实现」的绑定，契约本身在 model-manifest.js。
 */

import { Suspense, useEffect, useState } from "react";
import { Canvas } from "@react-three/fiber";
import { ContactShadows, Environment, Lightformer, OrbitControls } from "@react-three/drei";

import { A1Model } from "./a1-model";
import { A1GlbModel } from "./a1-glb-model";
import { AmsLiteModel } from "./ams-lite-model";
import { ModelBoundary } from "./model-boundary";
import { resolveModelEntry } from "./model-manifest";
import { PrintedObject } from "./printed-object";

/** 机型 id → 组件实现（GLB 版 / 参数化回退 / 需叠加的配件模型）。 */
const MODEL_IMPLEMENTATIONS = {
  a1: {
    GlbModel: A1GlbModel,
    ProceduralModel: A1Model,
    // GLB 只有打印本体：AMS Lite 用参数化几何补齐
    AccessoryModel: AmsLiteModel
  }
};

/**
 * 真实打印件几何（T3-2）：
 * - `geometry`（`GET /artifacts/{id}/geometry` 的 payload）非空且含对象时，
 *   用真实网格渲染打印件（PrintedObject），并隐藏各机型的示意方块；
 * - `artifactId` 存在但 geometry 未就绪 → 几何在加载中：保留示意方块，
 *   角标注明「几何加载中」，不闪黑；
 * - 两者都缺 → 沿用示意方块（标注「示意」）。
 *
 * `plateChangeActive`（T3-4，可选）：当前层落在换盘层时由面板传入，
 * 除容器左上角的脉冲角标外，还会下发给模型做「喷头移向 AMS 侧」的示意位。
 *
 * 喷头位置估算角标（T3-3）：A1 固件不回传喷头坐标——
 * - 有层索引且层号有效 → 角标「喷头位置为层内估算」（层 bbox 内受限扫描）；
 * - 无层索引但打印中/暂停 → 角标「喷头位置未知（按进度估算高度）」；
 * - 其余情况不显示（喷头在待机位，无位置可估）。
 */
export function TwinView({
  state,
  layerIndex = null,
  printerModel = null,
  geometry = null,
  artifactId = null,
  plateChangeActive = false
}) {
  const entry = resolveModelEntry(printerModel);
  const impl = MODEL_IMPLEMENTATIONS[entry.id] ?? MODEL_IMPLEMENTATIONS.a1;

  // 喷头位置可信度（T3-3）：决定右下角估算角标的有无与文案
  const rows = Array.isArray(layerIndex?.layers) ? layerIndex.layers : [];
  const layerNum = Number(state?.layer_num);
  const poseFromLayerIndex = rows.length > 0 && Number.isFinite(layerNum) && layerNum >= 1;
  const printActive = ["RUNNING", "PAUSE", "PAUSED"].includes(
    String(state?.gcode_state ?? "").trim().toUpperCase()
  );
  const poseUnknown = !poseFromLayerIndex && printActive;

  const geometryReady = Boolean(
    geometry && Array.isArray(geometry.objects) && geometry.objects.length > 0
  );
  const geometryPending = !geometryReady && Boolean(artifactId);

  const [mode, setMode] = useState("checking");

  useEffect(() => {
    let cancelled = false;
    fetch(entry.glbPath, { method: "HEAD" })
      .then((res) => {
        if (!cancelled) setMode(res.ok ? "glb" : "procedural");
      })
      .catch(() => {
        if (!cancelled) setMode("procedural");
      });
    return () => {
      cancelled = true;
    };
  }, [entry.glbPath]);

  const usingGlb = mode === "glb";
  const { GlbModel, ProceduralModel, AccessoryModel } = impl;

  return (
    <div
      className={
        "relative h-[420px] w-full overflow-hidden rounded-xl ring-1 ring-black/10 dark:ring-white/10 " +
        // 摄影棚「无缝背景墙」：径向渐变，上亮下收，避免纯黑的生硬对比
        "bg-[radial-gradient(120%_95%_at_50%_0%,#f8fafc_0%,#e9eef5_55%,#dbe2ec_100%)] " +
        "dark:bg-[radial-gradient(120%_95%_at_50%_0%,#1d2432_0%,#141925_58%,#0e121b_100%)]"
      }
    >
      <Canvas
        camera={{ position: [820, 560, 960], fov: 30, near: 1, far: 8000 }}
        dpr={[1, 2]}
        gl={{ antialias: true, alpha: true }}
        style={{ background: "transparent" }}
      >
        {/*
          IBL（基于图像的环境光照）：产品查看器的业界标准配方。
          用 Lightformer 程序化生成环境贴图（不下载 HDRI 文件，内网可用），
          材质获得真实反射光泽，比纯方向光的「塑料感」高一档。
          frames 默认静态渲染一次，无运行时开销。
        */}
        <Environment resolution={256}>
          {/* 顶部大柔光箱：主反射来源 */}
          <Lightformer intensity={2.2} rotation-x={Math.PI / 2} position={[0, 5, 0]} scale={[12, 12, 1]} color="#ffffff" />
          {/* 左侧冷条形光：勾出机身棱线 */}
          <Lightformer intensity={1.6} position={[-5, 1.5, -1]} rotation-y={Math.PI / 2} scale={[8, 2.5, 1]} color="#e8f0ff" />
          {/* 右侧暖光：与主光呼应 */}
          <Lightformer intensity={1.2} position={[5, 1, 1]} rotation-y={-Math.PI / 2} scale={[8, 2.5, 1]} color="#fff2e2" />
          {/* 背部轮廓光：把模型从背景里「切」出来 */}
          <Lightformer intensity={1.1} position={[0, 2, -6]} scale={[10, 4, 1]} color="#cdd9ff" />
          {/* 地面弱反弹 */}
          <Lightformer intensity={0.5} rotation-x={-Math.PI / 2} position={[0, -4, 0]} scale={[12, 12, 1]} color="#b8bec9" />
        </Environment>

        {/* 直光只负责方向性阴影感，环境亮度交给上面的 IBL（分工原则：环境归 IBL，方向归直光） */}
        <directionalLight position={[420, 760, 520]} intensity={1.1} color="#fff2e2" />
        <directionalLight position={[-480, 320, -420]} intensity={0.45} color="#bcd4ff" />

        {usingGlb ? (
          <ModelBoundary
            fallback={
              <ProceduralModel
                state={state}
                layerIndex={layerIndex}
                hidePart={geometryReady}
                plateChangeActive={plateChangeActive}
              />
            }
            onError={() => setMode("procedural")}
          >
            <Suspense fallback={null}>
              <GlbModel
                state={state}
                layerIndex={layerIndex}
                hidePart={geometryReady}
                plateChangeActive={plateChangeActive}
              />
              {AccessoryModel ? <AccessoryModel state={state} /> : null}
            </Suspense>
          </ModelBoundary>
        ) : (
          <ProceduralModel
            state={state}
            layerIndex={layerIndex}
            hidePart={geometryReady}
            plateChangeActive={plateChangeActive}
          />
        )}

        {geometryReady ? <PrintedObject geometry={geometry} layerIndex={layerIndex} state={state} /> : null}

        <ContactShadows
          position={[0, -85, 0]}
          opacity={0.45}
          scale={2000}
          blur={2.6}
          far={520}
          resolution={512}
        />
        <OrbitControls
          enablePan
          minDistance={380}
          maxDistance={2400}
          maxPolarAngle={Math.PI / 2.05}
          target={[0, 215, 0]}
        />
      </Canvas>

      <div className="pointer-events-none absolute bottom-2 left-3 text-[11px] text-slate-500/80 dark:text-white/45">
        拖拽旋转 · 滚轮缩放
      </div>
      {poseFromLayerIndex || poseUnknown ? (
        <div className="pointer-events-none absolute bottom-2 right-3 rounded-full bg-slate-900/5 px-2 py-0.5 text-[11px] text-slate-600 ring-1 ring-slate-900/10 dark:bg-white/10 dark:text-white/70 dark:ring-white/10">
          {poseFromLayerIndex ? "喷头位置为层内估算" : "喷头位置未知（按进度估算高度）"}
        </div>
      ) : null}
      {plateChangeActive ? (
        <div className="pointer-events-none absolute left-3 top-2 flex animate-pulse items-center gap-1.5 rounded-full bg-[#0071e3] px-2.5 py-1 text-[11px] font-medium text-white shadow-sm dark:bg-[#0a84ff]">
          <span className="relative flex h-1.5 w-1.5">
            <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-white opacity-70" />
            <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-white" />
          </span>
          换盘中
        </div>
      ) : null}
      <div className="pointer-events-none absolute right-3 top-2 rounded-full bg-slate-900/5 px-2 py-0.5 text-[11px] text-slate-600 ring-1 ring-slate-900/10 dark:bg-white/10 dark:text-white/70 dark:ring-white/10">
        {usingGlb ? "真实模型 (GLB)" : "参数化模型"}
        {geometryReady
          ? " · 真实打印件"
          : geometryPending
            ? " · 打印件几何加载中"
            : " · 打印件示意"}
        {layerIndex ? " · 层索引驱动" : ""}
      </div>
    </div>
  );
}
