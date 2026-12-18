"use client";

import { useEffect, useMemo, useState } from "react";
import { toast } from "sonner";

import { listScultaParts, generateScultaPart } from "../../lib/sculta-parts-api";
import {
  collectScultaParams,
  formatScultaBytes,
  formatScultaParamRange,
  initialScultaParamValues
} from "../../lib/sculta-generation";
import { Button } from "../ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../ui/card";
import { Input } from "../ui/input";
import { Label } from "../ui/label";
import { NativeSelect } from "../ui/native-select";

/**
 * T7-3：Sculta 参数化校准/实用件按需生成。
 *
 * 参数定义由后端 `/sculta/parts` 提供（单一事实源）；本组件只负责收集
 * 数值、提交生成、触发浏览器下载。静态预生成件仍由上方卡片直接下载。
 */
export default function ScultaPartGenerator() {
  const [catalog, setCatalog] = useState(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(null);
  const [partId, setPartId] = useState("");
  const [values, setValues] = useState({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);

  useEffect(() => {
    let alive = true;
    (async () => {
      setLoading(true);
      setLoadError(null);
      try {
        const data = await listScultaParts();
        if (!alive) return;
        setCatalog(data);
        const first = data?.parts?.[0];
        if (first) {
          setPartId(first.id);
          setValues(initialScultaParamValues(first));
        }
      } catch (err) {
        if (alive) setLoadError(err?.message || "无法读取 Sculta 参数定义");
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  const part = useMemo(
    () => (catalog?.parts || []).find((item) => item.id === partId) || null,
    [catalog, partId]
  );
  const available = catalog?.available === true;

  function onPartChange(event) {
    const nextId = event.target.value;
    const nextPart = (catalog?.parts || []).find((item) => item.id === nextId) || null;
    setPartId(nextId);
    setValues(nextPart ? initialScultaParamValues(nextPart) : {});
    setError(null);
    setResult(null);
  }

  function resetDefaults() {
    if (!part) return;
    setValues(initialScultaParamValues(part));
    setError(null);
  }

  async function onSubmit(event) {
    event.preventDefault();
    if (!part || busy || !available) return;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const payload = collectScultaParams(part, values);
      const defaultTimeout = Number(catalog?.runtime?.default_timeout_s) || 20;
      const generated = await generateScultaPart(part.id, payload, {
        timeoutMs: Math.max(30000, Math.round(defaultTimeout * 1000) + 5000)
      });
      const url = URL.createObjectURL(generated.blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = generated.filename;
      link.rel = "noopener";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setResult(generated);
      toast.success(`已生成 ${generated.filename}`);
    } catch (err) {
      const message = err?.message || "生成失败";
      setError(message);
      toast.error(`生成失败：${message}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="text-base">自定义参数生成</CardTitle>
            <CardDescription>
              按需调用 Sculta CLI 生成校准/实用件 STL；不覆盖上方静态预生成文件。
            </CardDescription>
          </div>
          {catalog ? (
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                available
                  ? "bg-emerald-500/10 text-emerald-700 dark:text-emerald-400"
                  : "bg-amber-500/10 text-amber-700 dark:text-amber-400"
              }`}
            >
              {available
                ? catalog.version
                  ? `Sculta ${catalog.version}`
                  : "Sculta 就绪"
                : "Sculta CLI 不可用"}
            </span>
          ) : null}
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        {loading ? <p className="text-sm text-muted-foreground">正在读取参数定义…</p> : null}

        {loadError ? (
          <p className="text-sm text-destructive">读取参数定义失败：{loadError}</p>
        ) : null}

        {catalog && !available ? (
          <div className="rounded-xl border border-amber-500/20 bg-amber-500/[0.06] p-3 text-sm text-amber-800 dark:text-amber-300">
            <p className="font-medium">当前服务端未找到 Sculta CLI</p>
            <p className="mt-1 text-xs leading-relaxed">{catalog.message}</p>
            <p className="mt-1 text-xs leading-relaxed">
              上方静态预生成 STL 仍可正常下载；本机开发请在仓库执行
              <code className="mx-1 rounded bg-black/[0.05] px-1 py-0.5 dark:bg-white/10">
                cd tools/sculta && npm ci
              </code>
              ，容器部署可通过 <code>SCULTA_CLI</code> 指定外部可执行文件。
            </p>
          </div>
        ) : null}

        {part ? (
          <form className="space-y-4" onSubmit={onSubmit}>
            <div className="max-w-sm space-y-1">
              <Label htmlFor="sculta-part-id">零件</Label>
              <NativeSelect
                id="sculta-part-id"
                value={partId}
                onChange={onPartChange}
                disabled={busy}
              >
                {(catalog.parts || []).map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </NativeSelect>
              {part.description ? (
                <p className="text-xs text-muted-foreground">{part.description}</p>
              ) : null}
            </div>

            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {part.params.map((param) => (
                <div key={param.key} className="space-y-1">
                  <div className="flex items-baseline justify-between gap-2">
                    <Label htmlFor={`sculta-param-${param.key}`}>{param.label}</Label>
                    <span className="shrink-0 text-[11px] text-muted-foreground">
                      {formatScultaParamRange(param)}
                    </span>
                  </div>
                  <Input
                    id={`sculta-param-${param.key}`}
                    type="number"
                    required
                    min={param.min}
                    max={param.max}
                    step={param.step}
                    value={values[param.key] ?? ""}
                    disabled={busy || !available}
                    onChange={(event) =>
                      setValues((prev) => ({ ...prev, [param.key]: event.target.value }))
                    }
                  />
                  {param.description ? (
                    <p className="text-[11px] leading-relaxed text-muted-foreground">
                      {param.description}
                    </p>
                  ) : null}
                </div>
              ))}
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Button type="submit" disabled={busy || !available}>
                {busy ? "生成中…" : "生成并下载 STL"}
              </Button>
              <Button
                type="button"
                variant="secondary"
                onClick={resetDefaults}
                disabled={busy}
              >
                恢复默认
              </Button>
              <span className="text-xs text-muted-foreground">
                参数由后端二次校验；单次默认超时 {catalog?.runtime?.default_timeout_s ?? 20}s。
              </span>
            </div>
          </form>
        ) : null}

        {error ? (
          <p className="break-words text-sm text-destructive">生成失败：{error}</p>
        ) : null}

        {result ? (
          <div className="rounded-xl border border-emerald-500/20 bg-emerald-500/[0.06] p-3 text-sm text-emerald-800 dark:text-emerald-300">
            已生成 <span className="font-medium">{result.filename}</span>
            {result.triangles ? ` · ${result.triangles} 三角面` : ""} ·{" "}
            {formatScultaBytes(result.size)}
            {result.elapsedS !== null ? ` · ${result.elapsedS.toFixed(2)}s` : ""}
          </div>
        ) : null}

        {catalog?.boundaries?.length ? (
          <details className="rounded-xl border border-black/[0.07] p-3 dark:border-white/10">
            <summary className="cursor-pointer text-xs font-medium">
              运行边界与许可说明
            </summary>
            <ul className="mt-2 list-disc space-y-1 pl-4 text-xs text-muted-foreground">
              {catalog.boundaries.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </details>
        ) : null}
      </CardContent>
    </Card>
  );
}
