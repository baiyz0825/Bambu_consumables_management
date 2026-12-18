"use client";

import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";

import { formatBytes, getArtifactChecks, listArtifacts } from "../../lib/plate-merger-api";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../ui/card";

/**
 * 产物打印前风险检查卡片（数字孪生 T4-4）。
 *
 * 后端 `GET /plate-merger/artifacts/{id}/checks` 基于 mesh 几何与切片元数据
 * 做启发式检查（贴床面积 / 薄壁 / 高窄比 / 构建体积 / 耗材×热床温度 /
 * 切片器警告）。所有结果都只是**仅供参考的启发式提示**，不是切片仿真结论；
 * `note`（后端免责文案）必须始终展示，避免被误读成确定性判断。
 *
 * 纯函数（`severityLabel` / `severityVariant` / `worstSeverity` /
 * `summarizeRiskChecks` / `riskSummaryLine`）供 vitest 单测
 * （tests/artifact-risk-card.test.js），不依赖浏览器环境。
 */

/** 后端 severity → 中文标签 */
export function severityLabel(severity) {
  const key = String(severity || "");
  if (key === "ok") return "正常";
  if (key === "info") return "提示";
  if (key === "warning") return "注意";
  if (key === "error") return "异常";
  return key || "-";
}

/** 后端 severity → Badge variant（分色） */
export function severityVariant(severity) {
  const key = String(severity || "");
  if (key === "ok") return "success";
  if (key === "info") return "info";
  if (key === "warning") return "warning";
  if (key === "error") return "destructive";
  return "outline";
}

/** severity 的权重（越大越严重），用于取整体最差级别 */
const SEVERITY_WEIGHT = { ok: 0, info: 1, warning: 2, error: 3 };

/** 一组检查里的最差 severity；空列表返回 null */
export function worstSeverity(checks) {
  const list = Array.isArray(checks) ? checks : [];
  let worst = null;
  let weight = -1;
  for (const check of list) {
    const weightOf = SEVERITY_WEIGHT[check?.severity];
    if (weightOf == null) continue;
    if (weightOf > weight) {
      worst = check.severity;
      weight = weightOf;
    }
  }
  return worst;
}

/**
 * 后端 checks 端点 payload → 展示摘要（纯函数）。
 * @returns {{fileName: string, note: string, plateCount: number,
 *   summary: {ok: number, info: number, warning: number, error: number},
 *   worst: string|null, plates: [{plateIndex: number, plateName: string|null,
 *   worst: string|null, counts: {ok: number, info: number, warning: number, error: number},
 *   checks: [{code, severity, title, message, detail}]}]}}
 */
export function summarizeRiskChecks(payload) {
  const platesRaw = Array.isArray(payload?.plates) ? payload.plates : [];
  const summary = { ok: 0, info: 0, warning: 0, error: 0 };
  const plates = platesRaw.map((plate) => {
    const checks = Array.isArray(plate?.checks) ? plate.checks : [];
    const counts = { ok: 0, info: 0, warning: 0, error: 0 };
    for (const check of checks) {
      const key = check?.severity;
      if (key in counts) counts[key] += 1;
    }
    for (const key of Object.keys(summary)) summary[key] += counts[key];
    return {
      plateIndex: Number.isFinite(Number(plate?.plate_index)) ? Number(plate.plate_index) : 0,
      plateName: plate?.plate_name || null,
      counts,
      worst: worstSeverity(checks),
      checks: checks.map((check) => ({
        code: check?.code || "",
        severity: check?.severity || "ok",
        title: check?.title || "",
        message: check?.message || "",
        detail: check?.detail && typeof check.detail === "object" ? check.detail : {}
      }))
    };
  });
  return {
    fileName: payload?.file_name || "",
    note: payload?.note || "",
    plateCount: Number.isFinite(Number(payload?.plate_count)) ? Number(payload.plate_count) : plates.length,
    summary,
    worst: worstSeverity(plates.flatMap((plate) => plate.checks)),
    plates
  };
}

/** 一行式摘要文案（产物列表里不打开展开时显示） */
export function riskSummaryLine(summary) {
  if (!summary) return "";
  const { summary: counts } = summary;
  const parts = [];
  if (counts.warning > 0) parts.push(`${counts.warning} 项注意`);
  if (counts.info > 0) parts.push(`${counts.info} 项提示`);
  if (counts.error > 0) parts.push(`${counts.error} 项异常`);
  if (parts.length === 0) return "启发式检查未发现风险";
  return `启发式提示：${parts.join("、")}`;
}

function CheckRow({ check }) {
  return (
    <li className="rounded-xl border border-black/[0.06] p-3 dark:border-white/10">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant={severityVariant(check.severity)}>{severityLabel(check.severity)}</Badge>
        <span className="text-sm font-medium text-foreground">{check.title || check.code}</span>
      </div>
      <p className="mt-1 break-words text-xs leading-relaxed text-muted-foreground">{check.message}</p>
    </li>
  );
}

function PlateChecks({ plate }) {
  const [expanded, setExpanded] = useState(false);
  const visibleCount = 2;
  const shown = expanded ? plate.checks : plate.checks.slice(0, visibleCount);
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span className="font-medium text-foreground">
          {plate.plateIndex ? `第 ${plate.plateIndex} 盘` : "单盘"}
        </span>
        {plate.worst ? <Badge variant={severityVariant(plate.worst)}>{severityLabel(plate.worst)}</Badge> : null}
      </div>
      <ul className="space-y-2">
        {shown.map((check, index) => (
          <CheckRow key={`${check.code}-${index}`} check={check} />
        ))}
      </ul>
      {plate.checks.length > visibleCount ? (
        <Button type="button" variant="link" size="sm" onClick={() => setExpanded((v) => !v)}>
          {expanded ? "收起明细" : `查看全部 ${plate.checks.length} 项`}
        </Button>
      ) : null}
    </div>
  );
}

/** 单个产物的风险卡片：拉取 /artifacts/{id}/checks 并展示摘要 + 明细折叠 */
export default function ArtifactRiskCard({ artifactId, fileName, sizeText = null }) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [summary, setSummary] = useState(null);
  const [expanded, setExpanded] = useState(false);

  const load = useCallback(async () => {
    if (!artifactId) return;
    setLoading(true);
    setError(null);
    try {
      const payload = await getArtifactChecks(artifactId);
      setSummary(summarizeRiskChecks(payload));
    } catch (err) {
      setError(err?.message || "加载失败");
    } finally {
      setLoading(false);
    }
  }, [artifactId]);

  useEffect(() => {
    load();
  }, [load]);

  if (!artifactId) return null;

  return (
    <div className="rounded-xl border border-black/[0.06] p-3 dark:border-white/10">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <div className="break-all text-sm font-medium text-foreground">{fileName || "未命名产物"}</div>
          {sizeText ? <div className="text-xs text-muted-foreground">{sizeText}</div> : null}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {loading ? <Badge variant="info">检查中…</Badge> : null}
          {!loading && error ? <Badge variant="destructive">检查失败</Badge> : null}
          {!loading && !error && summary ? (
            <Badge variant={severityVariant(summary.worst)}>{severityLabel(summary.worst)}</Badge>
          ) : null}
          <Button type="button" variant="ghost" size="sm" onClick={load} disabled={loading}>
            重查
          </Button>
        </div>
      </div>

      <div className="mt-1 break-words text-xs text-muted-foreground">
        {error ? `加载失败：${error}` : summary ? riskSummaryLine(summary) : ""}
      </div>

      {summary && summary.note ? (
        <p className="mt-1 break-words text-xs leading-relaxed text-muted-foreground">{summary.note}</p>
      ) : null}

      {summary ? (
        <div className="mt-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setExpanded((v) => !v)}
            aria-expanded={expanded}
          >
            {expanded ? "收起风险明细" : "展开风险明细"}
          </Button>
          {expanded ? (
            <div className="mt-2 space-y-3">
              {summary.plates.map((plate) => (
                <PlateChecks key={plate.plateIndex} plate={plate} />
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/** 产物风险面板：列出最近登记的产物，每个产物一张内联风险摘要（T4-4c） */
export function ArtifactRiskPanel({ limit = 8 }) {
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const rows = await listArtifacts({ limit });
      setItems(Array.isArray(rows) ? rows : []);
    } catch (err) {
      toast.error(`产物列表加载失败：${err?.message || "未知错误"}`);
    } finally {
      setLoading(false);
    }
  }, [limit]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  return (
    <Card>
      <CardHeader>
        <div className="flex items-start justify-between gap-2">
          <div>
            <CardTitle className="text-base">产物打印前风险检查（启发式 · 仅供参考）</CardTitle>
            <CardDescription>
              对已登记产物做网格几何与切片元数据的启发式风险提示（贴床面积 / 薄壁 /
              高窄比 / 越界 / 耗材×热床温度）。这些是经验规则提示，不是切片仿真结论。
            </CardDescription>
          </div>
          <Button type="button" variant="ghost" size="sm" onClick={refresh} disabled={loading}>
            刷新
          </Button>
        </div>
      </CardHeader>
      <CardContent className="space-y-2">
        {loading ? <div className="text-sm text-muted-foreground">加载中…</div> : null}
        {!loading && items.length === 0 ? (
          <div className="rounded-xl border border-dashed border-black/15 p-4 text-center text-xs text-muted-foreground dark:border-white/20">
            还没有登记产物。上传或合盘生成产物后，这里会显示每个产物的风险摘要。
          </div>
        ) : null}
        {items.map((artifact) => (
          <ArtifactRiskCard
            key={artifact.id}
            artifactId={artifact.id}
            fileName={artifact.file_name}
            sizeText={[formatBytes(artifact.file_size), artifact.kind === "source_3mf" ? "普通 3MF" : "合盘产物"]
              .filter(Boolean)
              .join(" · ")}
          />
        ))}
      </CardContent>
    </Card>
  );
}
