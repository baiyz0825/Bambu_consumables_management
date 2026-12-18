import { afterEach, describe, expect, it } from "vitest";

import {
  CAMERA_DEFAULT_INTERVAL_SEC,
  CAMERA_INTERVAL_CHOICES,
  cameraFrameUrl,
  cameraStatusMeta,
  normalizeIntervalSec,
  shouldPoll
} from "../lib/camera-api";

/**
 * T4-1c 前端纯函数测试：只测 `lib/camera-api.js`（URL 拼装 / 间隔归一化 /
 * 状态映射 / 轮询开关），不 import React 组件与浏览器 API。
 */

const BASE = process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000";

afterEach(() => {
  delete process.env.NEXT_PUBLIC_API_BASE_URL;
});

describe("cameraFrameUrl", () => {
  it("拼出 /printers/{id}/camera/frame", () => {
    expect(cameraFrameUrl("abc-123")).toBe(`${BASE}/printers/abc-123/camera/frame`);
  });

  it("带 cacheBust 时追加 ?ts= 防缓存", () => {
    const url = cameraFrameUrl("abc-123", 1700000000000);
    expect(url).toBe(`${BASE}/printers/abc-123/camera/frame?ts=1700000000000`);
  });

  it("cacheBust 为 null/空串时不追加查询", () => {
    expect(cameraFrameUrl("abc-123", null)).toBe(`${BASE}/printers/abc-123/camera/frame`);
    expect(cameraFrameUrl("abc-123", "")).toBe(`${BASE}/printers/abc-123/camera/frame`);
  });

  it("printerId 做 encode 防路径破坏", () => {
    const url = cameraFrameUrl("x/y z");
    expect(url).toContain("/printers/x%2Fy%20z/camera/frame");
  });

  it("读取 window 之外的运行时 env（node 环境下走 NEXT_PUBLIC_API_BASE_URL）", () => {
    process.env.NEXT_PUBLIC_API_BASE_URL = "https://api.example.com";
    expect(cameraFrameUrl("id")).toBe("https://api.example.com/printers/id/camera/frame");
  });
});

describe("normalizeIntervalSec", () => {
  it("合法值原样（取整）返回", () => {
    expect(normalizeIntervalSec(2)).toBe(2);
    expect(normalizeIntervalSec(5)).toBe(5);
    expect(normalizeIntervalSec("3.6")).toBe(4);
  });

  it("非法/缺省回退默认 2s", () => {
    expect(normalizeIntervalSec(undefined)).toBe(CAMERA_DEFAULT_INTERVAL_SEC);
    expect(normalizeIntervalSec(Number.NaN)).toBe(CAMERA_DEFAULT_INTERVAL_SEC);
    expect(normalizeIntervalSec("abc")).toBe(CAMERA_DEFAULT_INTERVAL_SEC);
  });

  it("非正数回退默认（防止把后端短连接打爆）", () => {
    expect(normalizeIntervalSec(0)).toBe(CAMERA_DEFAULT_INTERVAL_SEC);
    expect(normalizeIntervalSec(-3)).toBe(CAMERA_DEFAULT_INTERVAL_SEC);
  });

  it("钳位到 [1, 60]", () => {
    expect(normalizeIntervalSec(0.4)).toBe(1);
    expect(normalizeIntervalSec(100)).toBe(60);
  });

  it("自定义 fallback 生效", () => {
    expect(normalizeIntervalSec("x", 7)).toBe(7);
  });

  it("档位常量包含默认值", () => {
    expect(CAMERA_INTERVAL_CHOICES).toContain(CAMERA_DEFAULT_INTERVAL_SEC);
  });
});

describe("cameraStatusMeta", () => {
  it("ok：绿色实时画面", () => {
    const meta = cameraStatusMeta("ok");
    expect(meta.label).toBe("实时画面");
    expect(meta.dot).toContain("34c759");
  });

  it("error：摄像头不可用（红色）", () => {
    const meta = cameraStatusMeta("error");
    expect(meta.label).toBe("摄像头不可用");
    expect(meta.dot).toContain("destructive");
  });

  it("paused：橙色暂停提示", () => {
    const meta = cameraStatusMeta("paused");
    expect(meta.label).toBe("已暂停刷新");
    expect(meta.dot).toContain("ff9500");
  });

  it("loading 与未知状态回退连接占位", () => {
    expect(cameraStatusMeta("loading").label).toBe("连接摄像头…");
    expect(cameraStatusMeta("weird").label).toBe("连接摄像头…");
  });
});

describe("shouldPoll", () => {
  it("可见且未暂停才轮询", () => {
    expect(shouldPoll(true, false)).toBe(true);
    expect(shouldPoll(true, true)).toBe(false);
    expect(shouldPoll(false, false)).toBe(false);
  });

  it("非布尔入参按真值收敛", () => {
    expect(shouldPoll(1, 0)).toBe(true);
    expect(shouldPoll(undefined, undefined)).toBe(false);
  });
});
