import { describe, expect, it } from "vitest";

import {
  collectScultaParams,
  formatScultaBytes,
  formatScultaParamRange,
  initialScultaParamValues,
  parseContentDispositionFilename
} from "../lib/sculta-generation";

describe("T7-3 Sculta 生成前端纯函数", () => {
  it("解析 Content-Disposition 文件名并回退", () => {
    expect(
      parseContentDispositionFilename('attachment; filename="temp-tower-custom.stl"')
    ).toBe("temp-tower-custom.stl");
    expect(parseContentDispositionFilename("attachment; filename=spool-holder-custom.stl")).toBe(
      "spool-holder-custom.stl"
    );
    expect(parseContentDispositionFilename('attachment; filename="../../evil.stl"')).toBe(
      "evil.stl"
    );
    expect(parseContentDispositionFilename('attachment; filename="foo"')).toBe("foo.stl");
    expect(parseContentDispositionFilename(null, "fallback.stl")).toBe("fallback.stl");
    expect(
      parseContentDispositionFilename(
        `filename="a${String.fromCharCode(10)}b.stl"`,
        "fallback.stl"
      )
    ).toBe(
      "ab.stl"
    );
  });

  it("参数初值与范围提示", () => {
    const part = {
      params: [
        { key: "segments", min: 3, max: 12, default: 8, unit: "段" },
        { key: "wall", min: 0.45, max: 0.8, default: 0.45, unit: "mm" }
      ]
    };
    expect(initialScultaParamValues(part)).toEqual({ segments: "8", wall: "0.45" });
    expect(formatScultaParamRange(part.params[0])).toBe("3 ~ 12 段");
    expect(formatScultaParamRange(part.params[1])).toBe("0.45 ~ 0.8 mm");
    expect(formatScultaParamRange(null)).toBe("");
  });

  it("表单值转数值负载，非法值交给后端报错", () => {
    const part = {
      params: [
        { key: "segments", type: "int" },
        { key: "wall", type: "float" },
        { key: "empty", type: "float" }
      ]
    };
    expect(collectScultaParams(part, { segments: "6", wall: "0.5", empty: "  " })).toEqual({
      segments: 6,
      wall: 0.5,
      empty: ""
    });
    expect(collectScultaParams(part, { segments: "abc", wall: "0.5", empty: "" })).toEqual({
      segments: "abc",
      wall: 0.5,
      empty: ""
    });
    expect(collectScultaParams(null, {})).toEqual({});
  });

  it("字节数格式化", () => {
    expect(formatScultaBytes(512)).toBe("512 B");
    expect(formatScultaBytes(2048)).toBe("2.0 KB");
    expect(formatScultaBytes(2 * 1024 * 1024)).toBe("2.00 MB");
    expect(formatScultaBytes(-1)).toBe("—");
    expect(formatScultaBytes("x")).toBe("—");
  });
});
