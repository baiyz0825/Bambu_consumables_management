"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { formatBytes, formatDuration, listArtifacts, registerSource3mf } from "../../lib/plate-merger-api";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../ui/card";

/**
 * 普通 3MF 层索引入口（数字孪生 T2-5）。
 *
 * 上传一个 Bambu 切片 3MF（不经合盘管线），后端登记为 kind=source_3mf 的
 * 产物并立即解析层索引（非法文件 422）；登记后的产物走与合盘产物相同的
 * `/artifacts/{id}/layers`、`/artifacts/{id}/geometry` 通路，供设备详情页
 * 的数字孪生读取逐层索引与真实几何。
 *
 * 纯函数 `summarizeSourceArtifact` / `sourceArtifactCopyText` 供 vitest 单测
 * （tests/source-3mf-upload.test.js），不依赖浏览器环境。
 */

/** 后端产物种类：合盘产物（历史记录的隐含值） */
export const KIND_MERGED = "merged";
/** 后端产物种类：普通单盘切片 3MF（不经合盘，供孪生预览） */
export const KIND_SOURCE_3MF = "source_3mf";

/** 产物种类的中文标签 */
export function sourceKindLabel(kind) {
  if (kind === KIND_SOURCE_3MF) return "普通 3MF";
  if (kind === KIND_MERGED) return "合盘产物";
  return kind || "-";
}

/**
 * 后端产物记录 → 展示摘要（纯函数）。
 * @returns {{id: string, fileName: string, kind: string, kindLabel: string,
 *   plateCount: number, layerCount: number|null, timeS: number|null,
 *   timeText: string, sizeText: string, createdAt: string|null}}
 */
export function summarizeSourceArtifact(artifact) {
  const options = artifact?.options && typeof artifact.options === "object" ? artifact.options : {};
  const layerRaw = Number(options.layer_count);
  const timeS = artifact?.total_time_s == null ? null : Number(artifact.total_time_s);
  return {
    id: artifact?.id ? String(artifact.id) : "",
    fileName: artifact?.file_name || "",
    kind: artifact?.kind || KIND_MERGED,
    kindLabel: sourceKindLabel(artifact?.kind),
    plateCount: Number.isFinite(Number(artifact?.plate_count)) ? Number(artifact.plate_count) : 0,
    layerCount: Number.isFinite(layerRaw) ? layerRaw : null,
    timeS: Number.isFinite(timeS) ? timeS : null,
    timeText: Number.isFinite(timeS) ? formatDuration(timeS) : "-",
    sizeText: formatBytes(artifact?.file_size),
    createdAt: artifact?.created_at || null
  };
}

/** 复制到剪贴板的文本（当前 = artifact id，供孪生联调用） */
export function sourceArtifactCopyText(artifact) {
  return artifact?.id ? String(artifact.id) : "";
}

function errorText(err) {
  const message = err?.message || "";
  return message ? `${message}` : "未知错误";
}

export default function SourceArtifactPanel() {
  const inputRef = useRef(null);
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const rows = await listArtifacts({ kind: KIND_SOURCE_3MF, limit: 50 });
      setItems(Array.isArray(rows) ? rows : []);
    } catch (err) {
      toast.error(`产物列表加载失败：${errorText(err)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  async function handlePick(fileList) {
    const file = (fileList || [])[0];
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".3mf")) {
      toast.error("只接受 .3mf 文件");
      return;
    }
    setUploading(true);
    setProgress(0);
    try {
      const result = await registerSource3mf(file, {
        onProgress: (value) => setProgress(value)
      });
      toast.success(
        `登记成功：${result.file_name}（${result.layer_count ?? 0} 层），可在设备详情页查看孪生预览`
      );
      await refresh();
    } catch (err) {
      toast.error(`3MF 登记失败：${errorText(err)}`);
    } finally {
      setUploading(false);
      setProgress(0);
      if (inputRef.current) inputRef.current.value = "";
    }
  }

  async function copyId(artifact) {
    const text = sourceArtifactCopyText(artifact);
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      toast.success("已复制产物 ID");
    } catch {
      // 剪贴板被拒绝（http 部署 / 权限）时退到选中提示
      toast.error(`复制失败，产物 ID：${text}`);
    }
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex items-start justify-between gap-2">
          <div>
            <CardTitle className="text-base">普通 3MF 层索引入口（数字孪生预览）</CardTitle>
            <CardDescription>
              上传一个 Bambu 切片 3MF（不经合盘），后端解析逐层索引与真实几何，
              供设备详情页的数字孪生预览。非法或未切片文件会被拒绝。
            </CardDescription>
          </div>
          <Badge variant="info" className="shrink-0">
            孪生
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        <input
          ref={inputRef}
          type="file"
          accept=".3mf"
          className="hidden"
          onChange={(e) => {
            const picked = Array.from(e.target.files || []);
            e.target.value = "";
            handlePick(picked);
          }}
        />
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="secondary"
            onClick={() => inputRef.current?.click()}
            disabled={uploading}
          >
            {uploading ? "上传中…" : "上传 3MF 用于孪生预览"}
          </Button>
          <Button type="button" variant="ghost" onClick={refresh} disabled={loading || uploading}>
            刷新列表
          </Button>
        </div>

        {uploading ? (
          <div className="space-y-1">
            <div className="h-2 w-full overflow-hidden rounded-full bg-black/10 dark:bg-white/10">
              <div
                className="h-full rounded-full bg-[#0071e3] transition-all dark:bg-[#0a84ff]"
                style={{ width: `${Math.max(progress, 4)}%` }}
              />
            </div>
            <div className="text-xs text-muted-foreground">上传进度 {progress}%（解析层索引在服务端进行，稍候）</div>
          </div>
        ) : null}

        <div className="space-y-2">
          {items.length === 0 && !loading ? (
            <div className="rounded-xl border border-dashed border-black/15 p-4 text-center text-xs text-muted-foreground dark:border-white/20">
              还没有登记过普通 3MF。上传后这里会列出产物（层数 / 盘数 / 时长）。
            </div>
          ) : null}
          {items.map((artifact) => {
            const summary = summarizeSourceArtifact(artifact);
            return (
              <div
                key={summary.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-black/[0.06] p-3 dark:border-white/10"
              >
                <div className="min-w-0">
                  <div className="break-all text-sm font-medium text-foreground">
                    {summary.fileName || "未命名产物"}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                    <span>{summary.layerCount == null ? "层数未知" : `${summary.layerCount} 层`}</span>
                    <span>·</span>
                    <span>{summary.plateCount} 盘</span>
                    <span>·</span>
                    <span>{summary.timeText}</span>
                    <span>·</span>
                    <span>{summary.sizeText}</span>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  <Badge variant="outline">{summary.kindLabel}</Badge>
                  <Button type="button" size="sm" variant="outline" onClick={() => copyId(artifact)}>
                    复制 ID
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      </CardContent>
    </Card>
  );
}
