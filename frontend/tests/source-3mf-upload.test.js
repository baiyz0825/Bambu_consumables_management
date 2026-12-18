import { describe, expect, it } from "vitest";

import {
  KIND_MERGED,
  KIND_SOURCE_3MF,
  sourceArtifactCopyText,
  sourceKindLabel,
  summarizeSourceArtifact
} from "../components/production/source-3mf-upload";

/**
 * T2-5 普通 3MF 层索引入口：只测纯函数（摘要映射 / 复制文本），
 * 不渲染 React 组件（vitest 为 node 环境，无 jsdom）。
 */

describe("sourceKindLabel", () => {
  it("source_3mf → 普通 3MF", () => {
    expect(sourceKindLabel(KIND_SOURCE_3MF)).toBe("普通 3MF");
  });

  it("merged → 合盘产物", () => {
    expect(sourceKindLabel(KIND_MERGED)).toBe("合盘产物");
  });

  it("缺失 / 未知值原样兜底", () => {
    expect(sourceKindLabel(undefined)).toBe("-");
    expect(sourceKindLabel("future_kind")).toBe("future_kind");
  });
});

describe("summarizeSourceArtifact", () => {
  it("source_3mf 记录映射出层数 / 盘数 / 时长 / 大小", () => {
    const summary = summarizeSourceArtifact({
      id: "00000000-0000-0000-0000-000000000001",
      file_name: "挂钩.3mf",
      kind: KIND_SOURCE_3MF,
      plate_count: 1,
      total_time_s: 720,
      total_weight_g: 12.5,
      file_size: 1536,
      created_at: "2026-12-18T00:00:00+00:00",
      options: { kind: KIND_SOURCE_3MF, layer_count: 3 }
    });

    expect(summary.id).toBe("00000000-0000-0000-0000-000000000001");
    expect(summary.fileName).toBe("挂钩.3mf");
    expect(summary.kind).toBe(KIND_SOURCE_3MF);
    expect(summary.kindLabel).toBe("普通 3MF");
    expect(summary.plateCount).toBe(1);
    expect(summary.layerCount).toBe(3);
    expect(summary.timeS).toBe(720);
    expect(summary.timeText).toBe("12 分");
    expect(summary.sizeText).toBe("1.5 KB");
    expect(summary.createdAt).toBe("2026-12-18T00:00:00+00:00");
  });

  it("缺层数快照 / 缺时长时如实留空，不臆造数字", () => {
    const summary = summarizeSourceArtifact({
      id: "x",
      file_name: "a.3mf",
      plate_count: null,
      total_time_s: null,
      file_size: 0,
      options: {}
    });

    expect(summary.layerCount).toBeNull();
    expect(summary.timeS).toBeNull();
    expect(summary.timeText).toBe("-");
    expect(summary.plateCount).toBe(0);
  });

  it("options 非对象 / 记录为空时不抛异常", () => {
    expect(summarizeSourceArtifact({ id: "x", options: null }).layerCount).toBeNull();
    expect(summarizeSourceArtifact(null).id).toBe("");
  });
});

describe("sourceArtifactCopyText", () => {
  it("返回 artifact id 原文", () => {
    expect(sourceArtifactCopyText({ id: "abc" })).toBe("abc");
    expect(sourceArtifactCopyText({ id: 42 })).toBe("42");
  });

  it("缺失 id 返回空串（调用方据此跳过复制）", () => {
    expect(sourceArtifactCopyText({})).toBe("");
    expect(sourceArtifactCopyText(null)).toBe("");
  });
});
