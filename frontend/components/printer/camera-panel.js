"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import {
  CAMERA_DEFAULT_INTERVAL_SEC,
  CAMERA_INTERVAL_CHOICES,
  cameraFrameUrl,
  cameraStatusMeta,
  normalizeIntervalSec,
  shouldPoll
} from "../../lib/camera-api";
import { Button } from "../ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../ui/card";

/**
 * 打印机摄像头面板（T4-1c）。
 *
 * 单帧模式：`<img>` 定时刷新 `GET /printers/{id}/camera/frame`（`?ts=`
 * 防缓存），默认 2s 一帧（可调 1/2/5/10s）。选择单帧轮询而非 MJPEG 流：
 * 后端流模式是每帧重连的短连接，浏览器侧 `<img>` 轮询开销相同，却免管
 * 断流重建，且后端流一旦取帧失败会立即结束，轮询的降级路径更稳。
 *
 * 状态机（纯函数映射见 lib/camera-api.js `cameraStatusMeta`）：
 *
 * - `loading`：首帧未到 → 占位文案；
 * - `ok`：最近一帧加载成功；
 * - `error`：onError（404/502/网络）→「摄像头不可用」占位 + 重试按钮；
 * - `paused`：用户暂停 → 停止定时刷新（画面停留在最后一帧）。
 *
 * 打印中与待机都显示（不按打印状态门控）。摄像头属于设备侧增强项，
 * 任何失败都不打扰其他面板（不用 toast 刷屏）。
 */

const STATUS_LABEL = {
  loading: "连接摄像头…",
  ok: "实时画面",
  error: "摄像头不可用",
  paused: "已暂停刷新"
};

export function CameraPanel({ printerId }) {
  const [intervalSec, setIntervalSec] = useState(CAMERA_DEFAULT_INTERVAL_SEC);
  const [paused, setPaused] = useState(false);
  const [status, setStatus] = useState("loading");
  // 帧 URL 的防缓存时间戳；递增即触发下一帧加载
  const [ts, setTs] = useState(() => Date.now());

  // 定时刷新（暂停时停掉 interval）
  useEffect(() => {
    if (!printerId || !shouldPoll(true, paused)) return undefined;
    const ms = normalizeIntervalSec(intervalSec) * 1000;
    const timer = setInterval(() => {
      setStatus((prev) => (prev === "error" ? "loading" : prev));
      setTs(Date.now());
    }, ms);
    return () => clearInterval(timer);
  }, [printerId, paused, intervalSec]);

  // 卸载/换机时把状态复位（避免上一台机的画面/错误态串台）
  const printerIdRef = useRef(printerId);
  useEffect(() => {
    if (printerIdRef.current !== printerId) {
      printerIdRef.current = printerId;
      setStatus("loading");
      setPaused(false);
      setTs(Date.now());
    }
  }, [printerId]);

  const refreshNow = useCallback(() => {
    setStatus("loading");
    setTs(Date.now());
  }, []);

  const meta = cameraStatusMeta(paused ? "paused" : status);
  const showImage = Boolean(printerId) && status !== "error" && !paused;

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="text-base">摄像头</CardTitle>
            <CardDescription>单帧轮询，间隔可调；打印中与待机均可查看</CardDescription>
          </div>
          <div className="flex items-center gap-2" role="status" aria-live="polite">
            <span className={`h-2 w-2 shrink-0 rounded-full ${meta.dot}`} aria-hidden="true" />
            <span className={`text-xs font-medium ${meta.text}`}>{STATUS_LABEL[paused ? "paused" : status] || meta.label}</span>
          </div>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="relative flex min-h-[220px] items-center justify-center overflow-hidden rounded-lg border border-black/[0.06] bg-[#f5f5f7] dark:border-white/10 dark:bg-[#0a0a0a]">
          {showImage ? (
            /* key 变化即换 URL 重新加载；onerror 标记失败，onload 标记成功 */
            <img
              key={ts}
              src={cameraFrameUrl(printerId, ts)}
              alt="打印机摄像头画面"
              className="max-h-[360px] w-full object-contain"
              onError={() => setStatus("error")}
              onLoad={() => setStatus("ok")}
            />
          ) : (
            <div className="flex flex-col items-center gap-2 py-10 text-center">
              <p className="text-sm font-medium text-muted-foreground">
                {paused ? "画面已暂停（停留最后一帧）" : "摄像头不可用"}
              </p>
              {!paused ? (
                <p className="max-w-xs text-xs text-muted-foreground">
                  打印机不在线、LAN 访问码不正确或 6000 端口不可达；稍后会自动重试，也可立即重试。
                </p>
              ) : null}
              <Button variant="outline" size="sm" onClick={refreshNow}>
                {paused ? "取一帧" : "重试"}
              </Button>
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => setPaused((p) => !p)}>
            {paused ? "继续刷新" : "暂停刷新"}
          </Button>
          <Button variant="outline" size="sm" onClick={refreshNow}>
            立即刷新
          </Button>
          <div className="ml-auto flex items-center gap-1" role="group" aria-label="刷新间隔">
            {CAMERA_INTERVAL_CHOICES.map((choice) => (
              <button
                key={choice}
                type="button"
                aria-pressed={normalizeIntervalSec(intervalSec) === choice}
                onClick={() => setIntervalSec(choice)}
                className={`cursor-pointer rounded-full px-3 py-1 text-xs font-medium transition-colors ${
                  normalizeIntervalSec(intervalSec) === choice
                    ? "bg-foreground text-background"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                {choice}s
              </button>
            ))}
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
