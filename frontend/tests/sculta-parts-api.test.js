import { afterEach, describe, expect, it, vi } from "vitest";

import { generateScultaPart, listScultaParts } from "../lib/sculta-parts-api";

function headers(values) {
  const lookup = Object.fromEntries(
    Object.entries(values).map(([key, value]) => [key.toLowerCase(), value])
  );
  return { get: (name) => lookup[String(name).toLowerCase()] ?? null };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("T7-3 Sculta 前端 API 封装", () => {
  it("listScultaParts 请求参数定义接口", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: headers({ "content-type": "application/json" }),
      json: async () => ({ available: true, parts: [{ id: "temp-tower" }] })
    });
    vi.stubGlobal("fetch", fetchMock);

    const data = await listScultaParts();
    expect(data.available).toBe(true);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringMatching(/\/sculta\/parts$/),
      expect.objectContaining({ cache: "no-store" })
    );
  });

  it("generateScultaPart 提交 JSON 并返回 Blob 元数据", async () => {
    const blob = new Blob([new Uint8Array([1, 2, 3])], { type: "model/stl" });
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: headers({
        "content-type": "model/stl",
        "content-disposition": 'attachment; filename="temp-tower-custom.stl"',
        "x-sculta-triangles": "124",
        "x-sculta-size": "6284",
        "x-sculta-elapsed": "0.152"
      }),
      blob: async () => blob
    });
    vi.stubGlobal("fetch", fetchMock);

    const result = await generateScultaPart("temp-tower", { segments: 6 });
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringMatching(/\/sculta\/parts\/generate$/),
      expect.objectContaining({ method: "POST" })
    );
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      part_id: "temp-tower",
      params: { segments: 6 }
    });
    expect(result.blob).toBe(blob);
    expect(result.filename).toBe("temp-tower-custom.stl");
    expect(result.triangles).toBe(124);
    expect(result.size).toBe(6284);
    expect(result.elapsedS).toBeCloseTo(0.152);
  });

  it("generateScultaPart 将后端 detail 转为 ApiError", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 503,
      headers: headers({ "content-type": "application/json" }),
      json: async () => ({ detail: "未找到 Sculta CLI" })
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(generateScultaPart("temp-tower", {})).rejects.toMatchObject({
      message: "未找到 Sculta CLI",
      status: 503
    });
  });
});
