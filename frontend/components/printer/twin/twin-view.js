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
/**
 * 本文件只做「注册表数据 → 组件实现」的绑定，契约本身在 model-manifest.js。
 *
 * 3D 拾取（T3-6a）：点击喷头 / 龙门 / 热床 / AMS / 屏幕 → 浮动信息卡。
 * - 拾取解析 / 信息卡字段 / 位置钳制都是纯函数（`picking.js`，有单测）；
 * - 高亮复用各模型的锚点材质分桶路径（`state-mapping.selectionColor`）；
 * - reduced-motion 时高亮为静态（拾取不受影响）；WebGL 降级分支无 Canvas，
 *   自然无拾取，静态示意卡自带说明；
 * - AMS 信息卡内的「切换槽位」按钮走 `two-phase-run.js` 的共用两阶段
 *   确认流程（与设备控制面板同一套确认弹窗与确认码语义，T3-6c）。
 */

import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { Canvas, useThree } from "@react-three/fiber";
import { ContactShadows, Environment, Lightformer, OrbitControls } from "@react-three/drei";

import { A1Model } from "./a1-model";
import { A1GlbModel } from "./a1-glb-model";
import { AmsLiteGlbModel } from "./ams-lite-glb-model";
import { AmsLiteModel } from "./ams-lite-model";
import { AmsUnitModel } from "./ams-unit-model";
import { FallbackPrinterModel } from "./fallback-printer-model";
import { ModelBoundary } from "./model-boundary";
import { A1_GEOMETRY, resolveAccessoryPlan, resolveModelEntry } from "./model-manifest";
import { PrintedObject } from "./printed-object";
import { anchorFromObject, cardForAnchor, clampCardPosition, CARD_SIZE } from "./picking";
import { TwinInfoCard } from "./info-card";
import { useTwinState } from "./use-twin-state";
import { webglSupported } from "./webgl-support";
import { amsChange, formatGcodeState, formatStage, toNumber } from "../../../lib/printer-control-api";
import { ConfirmRequestDialog, useTwoPhaseRun } from "../two-phase-run";
import { Button } from "../../ui/button";

/** 机型 id → 组件实现（GLB 版 / 参数化回退 / 需叠加的配件模型）。 */
const MODEL_IMPLEMENTATIONS = {
  a1: {
    GlbModel: A1GlbModel,
    ProceduralModel: A1Model,
    AccessoryModel: AmsLiteModel,
    AccessoryGlbModel: AmsLiteGlbModel
  },
  a1mini: {
    GlbModel: A1GlbModel,
    ProceduralModel: FallbackPrinterModel,
    AccessoryModel: AmsLiteModel,
    AccessoryGlbModel: AmsLiteGlbModel
  },
  p1: {
    GlbModel: A1GlbModel,
    ProceduralModel: FallbackPrinterModel,
    AccessoryModel: AmsUnitModel
  },
  x1: {
    GlbModel: A1GlbModel,
    ProceduralModel: FallbackPrinterModel,
    AccessoryModel: AmsUnitModel
  }
};

/** 未来新增 registry 条目但尚未显式绑定实现时的安全兜底。 */
const DEFAULT_MODEL_IMPLEMENTATION = {
  GlbModel: A1GlbModel,
  ProceduralModel: FallbackPrinterModel,
  AccessoryModel: AmsLiteModel,
  AccessoryGlbModel: AmsLiteGlbModel
};

/**
 * 页面不可见 / 面板不在视口时的单帧同步（T3-5）：
 * frameloop 降为 "demand" 期间 SSE 仍会更新 state——这里在每次 state 变化、
 * 以及恢复活跃时主动 invalidate 一次，保证恢复后第一帧就是最新数据。
 */
function SyncOnState({ state, active }) {
  const invalidate = useThree((s) => s.invalidate);
  useEffect(() => {
    invalidate();
  }, [state, active, invalidate]);
  return null;
}

/**
 * WebGL 不可用时的静态示意卡（T3-5 健壮性）。
 *
 * 与 `model-boundary.js`（GLB 文件加载失败 → 参数化模型）分层不同：
 * WebGL 探测失败连 Canvas 都不能创建，是更早的一层，此时以纯 SVG
 * 示意图 + 文字状态兜底，保证设备详情页不白屏。
 */
function StaticTwinFallback({ state, geometryReady, modelLabel = null }) {
  // 阶段文案与实时面板一致：语义 stage 优先，退回 gcode_state 中文
  const stageLabel = formatStage(state?.stage) ?? formatGcodeState(state?.gcode_state) ?? "未知";
  const progress = toNumber(state?.progress);
  const running = String(state?.gcode_state ?? "").trim().toUpperCase() === "RUNNING";

  return (
    <div className="relative flex h-[420px] w-full flex-col items-center justify-center gap-2 rounded-xl ring-1 ring-black/10 dark:ring-white/10 bg-[radial-gradient(120%_95%_at_50%_0%,#f8fafc_0%,#e9eef5_55%,#dbe2ec_100%)] dark:bg-[radial-gradient(120%_95%_at_50%_0%,#1d2432_0%,#141925_58%,#0e121b_100%)]">
      {/* A1 门式结构示意：底座 + 双立柱 + 龙门 + 喷头 + 热床 */}
      <svg width="180" height="150" viewBox="0 0 180 150" aria-hidden="true">
        <rect x="25" y="118" width="130" height="20" rx="3" className="fill-slate-400/70 dark:fill-white/25" />
        <rect x="40" y="24" width="9" height="96" rx="2" className="fill-slate-400/60 dark:fill-white/20" />
        <rect x="131" y="24" width="9" height="96" rx="2" className="fill-slate-400/60 dark:fill-white/20" />
        <rect x="34" y="18" width="112" height="10" rx="2" className="fill-slate-500/70 dark:fill-white/30" />
        <rect x={running ? "96" : "48"} y="26" width="22" height="18" rx="2" className="fill-slate-600/80 dark:fill-white/40" />
        <rect x="52" y="102" width="76" height="8" rx="2" className="fill-slate-600/70 dark:fill-white/30" />
        {geometryReady ? (
          <rect x="70" y="80" width="40" height="22" rx="2" className="fill-[#0071e3]/50 dark:fill-[#0a84ff]/50" />
        ) : null}
      </svg>
      <div className="text-base font-semibold text-slate-700 dark:text-white/85">{stageLabel}</div>
      {progress !== null ? (
        <div className="text-xs text-slate-500 dark:text-white/55">总进度 {Math.round(progress)}%</div>
      ) : null}
      <div className="px-6 text-center text-xs text-slate-500 dark:text-white/45">
        当前环境不支持 WebGL（3D 已停用），以上为静态示意；其余实时数据不受影响。
      </div>
      <div className="absolute right-3 top-2 rounded-full bg-slate-900/5 px-2 py-0.5 text-[11px] text-slate-600 ring-1 ring-slate-900/10 dark:bg-white/10 dark:text-white/70 dark:ring-white/10">
        {modelLabel ? `${modelLabel} · ` : ""}静态示意{geometryReady ? " · 真实打印件" : " · 打印件示意"}
      </div>
    </div>
  );
}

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
  plateChangeActive = false,
  printerId = null,
  onRefresh = null
}) {
  const entry = resolveModelEntry(printerModel);
  const impl = MODEL_IMPLEMENTATIONS[entry.id] ?? DEFAULT_MODEL_IMPLEMENTATION;
  const modelGeometry = entry.geometry;
  const viewScale = modelGeometry.printerHeightMM / A1_GEOMETRY.printerHeightMM;

  // 归一化状态快照：模型驱动与信息卡共用（不新增请求）
  const tw = useTwinState(state);

  // —— 拾取（T3-6a）：当前选中的锚点 + 卡片位置 ——
  const [pick, setPick] = useState(null);

  // AMS 切槽走与设备控制面板同一套两阶段确认流程（T3-6c）
  const { run, busy, confirmRequest, confirmExecute, cancelConfirm } = useTwoPhaseRun({ printerId, onRefresh });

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
  const [reportedBedAnchor, setReportedBedAnchor] = useState(null);
  const reportBedAnchor = useCallback(
    (anchor) => {
      if (!anchor) return;
      setReportedBedAnchor({ path: entry.glbPath, ...anchor });
    },
    [entry.glbPath]
  );
  const glbBedAnchor =
    reportedBedAnchor?.path === entry.glbPath ? reportedBedAnchor : null;

  useEffect(() => {
    let cancelled = false;
    setMode("checking");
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

  // AMS Lite 配件独立探测：缺失时直接使用参数化回退，HEAD 成功后加载 GLB；
  // 文件存在但内容损坏时由下方 ModelBoundary 再兜底。
  const amsGlbPath = entry.ams?.glbPath ?? null;
  const [amsGlbAvailable, setAmsGlbAvailable] = useState(false);
  useEffect(() => {
    setAmsGlbAvailable(false);
    if (!amsGlbPath) return undefined;
    let cancelled = false;
    fetch(amsGlbPath, { method: "HEAD" })
      .then((res) => {
        if (!cancelled) setAmsGlbAvailable(Boolean(res.ok));
      })
      .catch(() => {
        if (!cancelled) setAmsGlbAvailable(false);
      });
    return () => {
      cancelled = true;
    };
  }, [amsGlbPath]);

  // —— WebGL 可用性（T3-5 健壮性，比 GLB 加载更早的一层）——
  // Canvas 创建失败的报错发生在 R3F 初始化内部，ModelBoundary 拦不住首帧，
  // 所以在渲染 Canvas 之前先探测；不支持则整卡降级为静态示意。
  const [webgl, setWebgl] = useState(null);
  useEffect(() => {
    setWebgl(webglSupported());
  }, []);

  // —— 渲染暂停（T3-5）：页面隐藏 / 面板滚出视口时 frameloop 降为 demand ——
  // SSE 数据照常更新（React 状态仍变），由 SyncOnState 在每次更新后
  // invalidate 一帧；恢复可见时同样先 invalidate 一次再回到 always 循环。
  const containerRef = useRef(null);
  const [inViewport, setInViewport] = useState(true);
  const [pageVisible, setPageVisible] = useState(true);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof IntersectionObserver === "undefined") return undefined;
    const observer = new IntersectionObserver(
      (entries) => {
        setInViewport(entries.some((e) => e.isIntersecting));
      },
      { threshold: 0 }
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (typeof document === "undefined") return undefined;
    const sync = () => setPageVisible(!document.hidden);
    sync();
    document.addEventListener("visibilitychange", sync);
    return () => document.removeEventListener("visibilitychange", sync);
  }, []);

  const renderActive = inViewport && pageVisible;

  const usingGlb = mode === "glb";
  const { GlbModel, ProceduralModel, AccessoryModel, AccessoryGlbModel } = impl;
  const accessoryPlan = resolveAccessoryPlan(entry, { glbAvailable: amsGlbAvailable });

  // —— 拾取事件处理（T3-6a）：解析锚点 → 打开信息卡 ——
  const handlePointerDown = (e) => {
    const hit = anchorFromObject(e.object);
    if (!hit) return;
    e.stopPropagation();
    const rect = containerRef.current?.getBoundingClientRect();
    const clamped = clampCardPosition(
      (e.nativeEvent.clientX ?? 0) - (rect?.left ?? 0),
      (e.nativeEvent.clientY ?? 0) - (rect?.top ?? 0),
      CARD_SIZE.width,
      CARD_SIZE.height,
      rect?.width ?? 0,
      rect?.height ?? 0
    );
    setPick({ anchor: hit.anchor, coilIndex: hit.coilIndex, x: clamped.x, y: clamped.y });
  };

  // hover 光标：命中锚点部件时才显示 pointer（reduced-motion 不影响拾取）
  const handlePointerOver = (e) => {
    if (anchorFromObject(e.object) && e.nativeEvent?.target?.style) {
      e.nativeEvent.target.style.cursor = "pointer";
    }
  };
  const handlePointerOut = (e) => {
    if (e.nativeEvent?.target?.style) e.nativeEvent.target.style.cursor = "";
  };

  // —— 信息卡字段（纯函数组装，数据源 tw + liveState 直取字段，不新增请求）——
  const cardInfo = pick
    ? cardForAnchor(pick.anchor, tw, {
        coilIndex: pick.coilIndex,
        nozzleTarget: toNumber(state?.nozzle_target_temper),
        bedTarget: toNumber(state?.bed_target_temper),
        stageLabel: formatStage(state?.stage) ?? formatGcodeState(state?.gcode_state),
        layerNum: toNumber(state?.layer_num),
        totalLayers: toNumber(state?.total_layer_num),
        progress: toNumber(state?.progress),
        trayNow: toNumber(state?.tray_now),
        trayTar: toNumber(state?.tray_tar),
        trays: Array.isArray(state?.ams_trays) ? state.ams_trays : [],
        hmsModules: Array.from(tw.hms.modules)
      })
    : null;

  // AMS 切槽按钮（T3-6c）：仅点中具体料盘（coilIndex 0-3）且传入了 printerId
  // 时出现；下发走与控制面板相同的两阶段确认流程，目标槽已在换料中则禁用
  const amsSlot =
    pick?.anchor === "ams" &&
    Number.isInteger(pick?.coilIndex) &&
    pick.coilIndex >= 0 &&
    pick.coilIndex <= 3 &&
    Boolean(printerId)
      ? pick.coilIndex
      : null;
  const trayTarNum = toNumber(state?.tray_tar);
  const amsActionDisabled = busy || (trayTarNum !== null && trayTarNum === amsSlot);

  // WebGL 探测完成且不可用 → 整卡静态降级（hook 已全部执行完，可安全提前返回）
  if (webgl === false) {
    return (
      <StaticTwinFallback
        state={state}
        geometryReady={geometryReady}
        modelLabel={entry.label}
      />
    );
  }

  return (
    <div
      ref={containerRef}
      className={
        "relative h-[420px] w-full overflow-hidden rounded-xl ring-1 ring-black/10 dark:ring-white/10 " +
        // 摄影棚「无缝背景墙」：径向渐变，上亮下收，避免纯黑的生硬对比
        "bg-[radial-gradient(120%_95%_at_50%_0%,#f8fafc_0%,#e9eef5_55%,#dbe2ec_100%)] " +
        "dark:bg-[radial-gradient(120%_95%_at_50%_0%,#1d2432_0%,#141925_58%,#0e121b_100%)]"
      }
    >
      <Canvas
        key={entry.id}
        camera={{
          position: [820 * viewScale, 560 * viewScale, 960 * viewScale],
          fov: 30,
          near: 1,
          far: 8000
        }}
        dpr={[1, 2]}
        frameloop={renderActive ? "always" : "demand"}
        gl={{ antialias: true, alpha: true }}
        style={{ background: "transparent" }}
        onPointerMissed={() => setPick(null)}
      >
        <SyncOnState state={state} active={renderActive} />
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

        {/*
          拾取层（T3-6a）：R3F 事件沿子树冒泡，模型子树的 mesh 命中都会
          冒到这个 group 的 handler，由 `anchorFromObject` 统一解析锚点
          （GLB 与参数化模型一套逻辑）。
        */}
        <group onPointerDown={handlePointerDown} onPointerOver={handlePointerOver} onPointerOut={handlePointerOut}>
          {usingGlb ? (
            <ModelBoundary
              fallback={
                <ProceduralModel
                  state={state}
                  layerIndex={layerIndex}
                  hidePart={geometryReady}
                  plateChangeActive={plateChangeActive}
                  selectedAnchor={pick?.anchor ?? null}
                  modelEntry={entry}
                  hideAms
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
                  selectedAnchor={pick?.anchor ?? null}
                  modelEntry={entry}
                  onBedAnchor={reportBedAnchor}
                />
              </Suspense>
            </ModelBoundary>
          ) : (
            <ProceduralModel
              state={state}
              layerIndex={layerIndex}
              hidePart={geometryReady}
              plateChangeActive={plateChangeActive}
              selectedAnchor={pick?.anchor ?? null}
              modelEntry={entry}
              hideAms
            />
          )}
          {accessoryPlan.kind === "glb" && AccessoryGlbModel ? (
            <ModelBoundary
              key={`ams-glb:${entry.id}:${accessoryPlan.glbPath}`}
              fallback={
                AccessoryModel ? (
                  <AccessoryModel
                    state={state}
                    selectedAnchor={pick?.anchor ?? null}
                    modelEntry={entry}
                  />
                ) : null
              }
              onError={() => setAmsGlbAvailable(false)}
            >
              <Suspense
                fallback={
                  AccessoryModel ? (
                    <AccessoryModel
                      state={state}
                      selectedAnchor={pick?.anchor ?? null}
                      modelEntry={entry}
                    />
                  ) : null
                }
              >
                <AccessoryGlbModel
                  state={state}
                  selectedAnchor={pick?.anchor ?? null}
                  modelEntry={entry}
                  glbPath={accessoryPlan.glbPath}
                />
              </Suspense>
            </ModelBoundary>
          ) : AccessoryModel ? (
            <AccessoryModel
              state={state}
              selectedAnchor={pick?.anchor ?? null}
              modelEntry={entry}
            />
          ) : null}
        </group>

        {geometryReady && mode !== "checking" && (!usingGlb || glbBedAnchor) ? (
          <PrintedObject
            geometry={geometry}
            layerIndex={layerIndex}
            state={state}
            modelGeometry={modelGeometry}
            bedAnchor={usingGlb ? glbBedAnchor : null}
            plateChangeActive={plateChangeActive}
          />
        ) : null}

        <ContactShadows
          position={[0, -85 * viewScale, 0]}
          opacity={0.45}
          scale={2000 * viewScale}
          blur={2.6}
          far={520}
          resolution={512}
        />
        <OrbitControls
          enablePan
          minDistance={380 * viewScale}
          maxDistance={2400 * viewScale}
          maxPolarAngle={Math.PI / 2.05}
          target={[0, 215 * viewScale, 0]}
        />
      </Canvas>

      <div className="pointer-events-none absolute bottom-2 left-3 text-[11px] text-slate-500/80 dark:text-white/45">
        拖拽旋转 · 滚轮缩放 · 点击部件查看信息
      </div>

      {cardInfo ? (
        <TwinInfoCard
          info={cardInfo}
          x={pick.x}
          y={pick.y}
          onClose={() => setPick(null)}
          footer={
            amsSlot !== null ? (
              <Button
                size="sm"
                variant="outline"
                className="w-full"
                onClick={() => run("ams", (t) => amsChange(printerId, amsSlot, t), `已下发 AMS 切换到槽位 ${amsSlot}`)}
                disabled={amsActionDisabled}
              >
                {busy ? "下发中…" : trayTarNum === amsSlot ? "该槽位换料中" : `切换到槽位 ${amsSlot}`}
              </Button>
            ) : null
          }
        />
      ) : null}

      {/* AMS 切槽的两阶段确认弹窗：与设备控制面板共用同一组件与确认码语义 */}
      <ConfirmRequestDialog
        confirmRequest={confirmRequest}
        busy={busy}
        onConfirm={confirmExecute}
        onCancel={cancelConfirm}
      />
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
        {entry.label} · {usingGlb ? "真实模型 (GLB)" : "参数化模型"}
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
