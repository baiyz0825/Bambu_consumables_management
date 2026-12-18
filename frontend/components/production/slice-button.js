"use client";

import { useCallback, useEffect, useState } from "react";

import { formatBytes, getSlicerStatus, listArtifacts, sliceArtifact } from "../../lib/plate-merger-api";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../ui/card";

/**
 * 产物行内「切片」按钮 + 结果摘要卡（数字孪生 T4-5d）。
 *
 * 点击后 `POST /plate-merger/artifacts/{id}/slice?plate=N` 同步等待本机
 * Bambu Studio CLI 切片，展示摘要（耗时 / 克重 / 层数 / 换料次数 / 警告）。
 * CLI 未配置时按钮禁用并提示安装/配置方式。
 *
 * 纯函数（`formatElapsed` / `formatWeight` / `summarizeSliceResult` /
 * `sliceStatusHint`）供 vitest 单测（tests/slice-button.test.js），
 * 不依赖浏览器环境。
 */

/** 秒 → 「x分y秒」（切片任务耗时的紧凑展示） */
export function formatElapsed(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const m = Math.floor(total / 60);
  const s = total % 60;
  if (m > 0) return `${m} 分 ${s} 秒`;
  return `${s} 秒`;
}

/** 克重展示：保留 1 位小数，缺失/非法返回 "—" */
export function formatWeight(grams) {
  const n = Number(grams);
  if (!Number.isFinite(n)) return "—";
  return `${n.toFixed(1)} g`;
}

/** 打印时长展示（复用「x小时y分」口径） */
export function formatPrintTime(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(total / 3600);
  const m = Math.round((total % 3600) / 60);
  if (h > 0) return `${h} 小时 ${m} 分`;
  return `${m} 分`;
}

/**
 * 后端 slice 响应 → 展示摘要（纯函数）。
 * @returns {{plate: number, elapsedText: string, printTimeText: string,
 *   weightText: string, layerCount: number|null, filamentChanges: number|null,
 *   slicerVersion: string|null, outputName: string, registered: boolean,
 *   filaments: [{slot, type, color, usedG}], warnings: [{msg, level, errorCode}]}}
 */
export function summarizeSliceResult(payload) {
  const plate = payload?.plate_summary || {};
  return {
    plate: Number.isFinite(Number(payload?.plate)) ? Number(payload.plate) : 0,
    elapsedText: formatElapsed(payload?.elapsed_s),
    printTimeText: formatPrintTime(plate.total_time_s ?? plate.prediction_s),
    weightText: formatWeight(plate.weight_g),
    layerCount: Number.isFinite(Number(plate.layer_count)) ? Number(plate.layer_count) : null,
    filamentChanges: Number.isFinite(Number(plate.filament_changes))
      ? Number(plate.filament_changes)
      : null,
    slicerVersion: payload?.slicer_version || null,
    outputName: payload?.output || "",
    registered: Boolean(payload?.registered),
    filaments: (Array.isArray(plate.filaments) ? plate.filaments : []).map((f) => ({
      slot: f?.slot ?? null,
      type: f?.type || "",
      color: f?.color || "",
      usedG: Number.isFinite(Number(f?.used_g)) ? Number(f.used_g) : null
    })),
    warnings: (Array.isArray(plate.warnings) ? plate.warnings : []).map((w) => ({
      msg: w?.msg || "",
      level: w?.level || "",
      errorCode: w?.error_code || ""
    }))
  };
}

/**
 * GET /slicer/status → 按钮态提示文案（纯函数）。
 * available=false 时返回中文安装/配置提示，否则返回 null。
 */
export function sliceStatusHint(status) {
  if (!status || status.available === false) {
    return "未找到 Bambu Studio CLI：请安装 Bambu Studio，或在服务端 BAMBU_STUDIO_CLI 配置 CLI 路径";
  }
  return null;
}

function SummaryRow({ label, value }) {
  if (value === null || value === undefined || value === "") return null;
  return (
    <div className="flex gap-2 text-xs">
      <span className="shrink-0 text-muted-foreground">{label}</span>
      <span className="break-words text-foreground">{value}</span>
    </div>
  );
}

/**
 * 产物行内切片按钮：点击 → POST slice → 内联结果摘要卡。
 * @param {object} props
 * @param {string} props.artifactId 产物 ID
 * @param {number} [props.plate=1] 切片盘号
 * @param {boolean} [props.sliceable=true] 后端产物记录的 sliceable 提示（T4-5c）
 */
export default function SliceButton({ artifactId, plate = 1, sliceable = true }) {
  const [slicerReady, setSlicerReady] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [summary, setSummary] = useState(null);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    let alive = true;
    getSlicerStatus()
      .then((status) => {
        if (alive) setSlicerReady(Boolean(status?.available));
      })
      .catch(() => {
        if (alive) setSlicerReady(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  const run = useCallback(async () => {
    if (!artifactId || busy) return;
    setBusy(true);
    setError(null);
    setSummary(null);
    try {
      const payload = await sliceArtifact(artifactId, { plate });
      setSummary(summarizeSliceResult(payload));
    } catch (err) {
      setError(err?.message || "切片失败");
    } finally {
      setBusy(false);
    }
  }, [artifactId, plate, busy]);

  if (!artifactId) return null;

  const hint = sliceStatusHint({ available: slicerReady });
  const disabled = busy || slicerReady !== true || sliceable === false;

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" size="sm" onClick={run} disabled={disabled}>
          {busy ? "切片中…" : "切片"}
        </Button>
        {busy ? <Badge variant="info">切片中，最长等待约 10 分钟</Badge> : null}
        {error ? <Badge variant="destructive">切片失败</Badge> : null}
        {summary && summary.warnings.length > 0 ? (
          <Badge variant="warning">{`${summary.warnings.length} 条切片警告`}</Badge>
        ) : null}
      </div>
      {hint ? <div className="text-xs text-muted-foreground">{hint}</div> : null}
      {error ? <div className="break-words text-xs text-destructive">切片失败：{error}</div> : null}

      {summary ? (
        <div className="space-y-2 rounded-xl border border-black/[0.06] p-3 dark:border-white/10">
          <SummaryRow label="盘号" value={summary.plate ? `第 ${summary.plate} 盘` : null} />
          <SummaryRow label="切片耗时" value={summary.elapsedText} />
          <SummaryRow label="预计打印" value={summary.printTimeText} />
          <SummaryRow label="耗材重量" value={summary.weightText} />
          <SummaryRow label="层数" value={summary.layerCount} />
          <SummaryRow label="换料次数" value={summary.filamentChanges} />
          {summary.slicerVersion ? (
            <SummaryRow label="切片器" value={summary.slicerVersion} />
          ) : null}
          {summary.outputName ? <SummaryRow label="产物" value={summary.outputName} /> : null}
          {summary.filaments.length > 0 ? (
            <SummaryRow
              label="耗材"
              value={summary.filaments
                .map((f) => [f.type, f.usedG != null ? `${f.usedG.toFixed(1)}g` : ""].filter(Boolean).join(" "))
                .filter(Boolean)
                .join("、")}
            />
          ) : null}
          {summary.warnings.length > 0 ? (
            <div>
              <Button
                type="button"
                variant="link"
                size="sm"
                className="h-auto p-0"
                onClick={() => setExpanded((v) => !v)}
                aria-expanded={expanded}
              >
                {expanded ? "收起切片警告" : `查看全部 ${summary.warnings.length} 条警告`}
              </Button>
              {expanded ? (
                <ul className="mt-1 space-y-1">
                  {summary.warnings.map((w, index) => (
                    <li key={`${w.errorCode}-${index}`} className="break-words text-xs text-muted-foreground">
                      {w.errorCode ? `[${w.errorCode}] ` : ""}
                      {w.msg}
                    </li>
                  ))}
                </ul>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/** 产物切片面板：列出最近产物，每个附行内切片按钮（T4-5d，与风险面板同层） */
export function SliceArtifactPanel({ limit = 8, fetchList = listArtifacts }) {
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      setLoading(true);
      try {
        const rows = await fetchList({ limit });
        if (alive) setItems(Array.isArray(rows) ? rows : []);
      } catch {
        if (alive) setItems([]);
      } finally {
        if (alive) setLoading(false);
      }
    };
    load();
    return () => {
      alive = false;
    };
  }, [limit, fetchList]);

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">产物切片（Bambu Studio CLI）</CardTitle>
        <CardDescription>
          对已登记产物用本机 Bambu Studio CLI 切指定盘，产出 .gcode.3mf
          并返回预计耗时 / 克重 / 层数 / 换料次数摘要。切片同步执行，同一时刻只允许一个任务。
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-2">
        {loading ? <div className="text-sm text-muted-foreground">加载中…</div> : null}
        {!loading && items.length === 0 ? (
          <div className="rounded-xl border border-dashed border-black/15 p-4 text-center text-xs text-muted-foreground dark:border-white/20">
            还没有登记产物。上传或合盘生成产物后，这里可以对每个产物发起切片。
          </div>
        ) : null}
        {items.map((artifact) => (
          <div
            key={artifact.id}
            className="rounded-xl border border-black/[0.06] p-3 dark:border-white/10"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0 break-all text-sm font-medium text-foreground">
                {artifact.file_name || "未命名产物"}
              </div>
              <div className="shrink-0 text-xs text-muted-foreground">
                {[formatBytes(artifact.file_size), artifact.kind === "source_3mf" ? "普通 3MF" : "合盘产物"]
                  .filter(Boolean)
                  .join(" · ")}
              </div>
            </div>
            <div className="mt-2">
              <SliceButton
                artifactId={artifact.id}
                plate={1}
                sliceable={artifact.sliceable !== false}
              />
            </div>
          </div>
        ))}
      </CardContent>
    </Card>
  );
}
