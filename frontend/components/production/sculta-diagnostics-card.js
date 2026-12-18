import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../ui/card";
import {
  buildScultaDiagnosticRows,
  DIAGNOSTIC_KIND_LABEL,
  DIAGNOSTIC_SEVERITY_LABEL,
  formatWallMM,
  summarizeScultaDiagnostics
} from "../../lib/sculta-diagnostics";

const STATUS_STYLE = {
  error: "bg-red-500/10 text-red-600 dark:text-red-400",
  warn: "bg-amber-500/10 text-amber-700 dark:text-amber-400",
  info: "bg-sky-500/10 text-sky-700 dark:text-sky-400",
  ok: "bg-emerald-500/10 text-emerald-700 dark:text-emerald-400"
};

function StatusPill({ tone = "ok", children }) {
  return (
    <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${STATUS_STYLE[tone] ?? STATUS_STYLE.ok}`}>
      {children}
    </span>
  );
}

function overallTone(counts) {
  if (counts.error > 0) return "error";
  if (counts.warn > 0) return "warn";
  return "ok";
}

/**
 * T5-4b：Sculta 构建期几何诊断卡片（生产 → 校准与实用件）。
 *
 * 数据来自构建期生成的 frontend/generated/sculta-diagnostics.json；页面不做
 * WASM 调用，也不宣称替代切片机/真机验证。
 */
export function ScultaDiagnosticsCard({ report }) {
  const summary = summarizeScultaDiagnostics(report);
  const rows = buildScultaDiagnosticRows(report);
  const printableRows = rows.filter((row) => row.kind === "printable");
  const twinRows = rows.filter((row) => row.kind !== "printable");
  const tone = overallTone(summary.diagnostics);
  const statusText =
    tone === "ok"
      ? "全部通过"
      : tone === "warn"
        ? `${summary.diagnostics.warn} 项警告`
        : `${summary.diagnostics.error} 项错误`;
  const boundaries = Array.isArray(report?.capabilities?.boundaries)
    ? report.capabilities.boundaries
    : [];
  const used = Array.isArray(report?.capabilities?.used) ? report.capabilities.used : [];
  const tool = report?.tool ?? {};

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="text-base">几何诊断（Sculta）</CardTitle>
            <CardDescription>
              构建期对内置工程模型与可打印件执行 inspect / lint / features / clearance / section。
            </CardDescription>
          </div>
          <StatusPill tone={tone}>{statusText}</StatusPill>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <div className="rounded-lg border border-black/[0.06] p-3 dark:border-white/10">
            <div className="text-xs text-muted-foreground">覆盖范围</div>
            <div className="mt-1 text-lg font-semibold">{summary.scripts} 脚本</div>
            <div className="text-xs text-muted-foreground">{summary.parts} 个零件</div>
          </div>
          <div className="rounded-lg border border-black/[0.06] p-3 dark:border-white/10">
            <div className="text-xs text-muted-foreground">水密 / 流形</div>
            <div className="mt-1 text-lg font-semibold">
              {summary.watertightParts}/{summary.parts}
            </div>
            <div className="text-xs text-muted-foreground">非流形与退化面由 lint 复核</div>
          </div>
          <div className="rounded-lg border border-black/[0.06] p-3 dark:border-white/10">
            <div className="text-xs text-muted-foreground">可打印件最薄壁</div>
            <div className="mt-1 text-lg font-semibold">
              {summary.minPrintableWallMM === null
                ? "—"
                : formatWallMM(summary.minPrintableWallMM)}
            </div>
            <div className="text-xs text-muted-foreground">单墙阈值参考 0.42 mm</div>
          </div>
          <div className="rounded-lg border border-black/[0.06] p-3 dark:border-white/10">
            <div className="text-xs text-muted-foreground">诊断项</div>
            <div className="mt-1 flex flex-wrap gap-1.5">
              {["error", "warn", "info"].map((severity) => (
                <StatusPill key={severity} tone={severity === "error" && summary.diagnostics.error === 0 ? "ok" : severity}>
                  {DIAGNOSTIC_SEVERITY_LABEL[severity]} {summary.diagnostics[severity]}
                </StatusPill>
              ))}
            </div>
            <div className="mt-1 text-xs text-muted-foreground">不阻塞下载</div>
          </div>
        </div>

        <div>
          <h3 className="text-sm font-semibold">可打印件</h3>
          <div className="mt-2 grid gap-3 md:grid-cols-2">
            {printableRows.map((row) => (
              <div
                key={row.id}
                className="rounded-lg border border-black/[0.07] p-3 dark:border-white/10"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="truncate text-sm font-medium">{row.file}</div>
                    <div className="text-xs text-muted-foreground">{row.partNames.join(", ") || "无零件"}</div>
                  </div>
                  <StatusPill tone={overallTone(row.counts)}>
                    {row.ok ? (row.watertight ? "水密" : "需检查") : "失败"}
                  </StatusPill>
                </div>
                <div className="mt-2 space-y-1 text-xs text-muted-foreground">
                  <div>{row.wallSummary}</div>
                  <div>{row.sectionSummary}</div>
                  {row.diagnostics.length > 0 ? (
                    <ul className="mt-1 space-y-0.5">
                      {row.diagnostics.map((item, index) => (
                        <li key={`${item.code}-${index}`} className={item.severity === "error" ? "text-red-600 dark:text-red-400" : "text-amber-700 dark:text-amber-400"}>
                          [{DIAGNOSTIC_SEVERITY_LABEL[item.severity] ?? item.severity}] {item.message}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        </div>

        <details className="rounded-lg border border-black/[0.07] p-3 dark:border-white/10">
          <summary className="cursor-pointer text-sm font-medium">
            工程模型 / AMS 资产（{twinRows.length}）
          </summary>
          <div className="mt-2 space-y-1.5 text-xs text-muted-foreground">
            {twinRows.map((row) => (
              <div key={row.id} className="flex flex-wrap items-center justify-between gap-2">
                <span>
                  {row.file} · {row.partNames.length} 零件 · {row.contactCount} 接触 · {row.clearanceCount} clearance
                </span>
                <StatusPill tone={overallTone(row.counts)}>
                  {row.ok && row.watertight ? "水密" : "需检查"}
                </StatusPill>
              </div>
            ))}
            <p className="pt-1">
              直接 clearance 对共面贴合可能报 INTERSECTING；诊断已用 lint 的 FlushContact 接触图消歧。
            </p>
          </div>
        </details>

        <details className="rounded-lg border border-black/[0.07] p-3 dark:border-white/10">
          <summary className="cursor-pointer text-sm font-medium">能力与边界</summary>
          <div className="mt-2 space-y-2 text-xs text-muted-foreground">
            <div className="flex flex-wrap gap-1.5">
              {used.map((item) => (
                <span key={item} className="rounded bg-muted px-1.5 py-0.5 font-mono">
                  {item}
                </span>
              ))}
            </div>
            <ul className="list-disc space-y-0.5 pl-4">
              {boundaries.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
            <p>
              工具：{tool.name ?? "sculta-3d"} {tool.version ?? ""} · 许可 {tool.license ?? "—"} ·
              {tool.runtime_dependency ? " 运行时依赖" : " 仅构建期使用"} ·
              复现：<code className="rounded bg-muted px-1 py-0.5">cd tools/sculta && npm run diagnose</code>
            </p>
          </div>
        </details>
      </CardContent>
    </Card>
  );
}
