#!/usr/bin/env node
/**
 * 截取新功能截图脚本。
 *
 * 用 Chrome headless 截取：
 * 1. 移动端视图（375x812，展示底部 Tab Bar）
 * 2. 暗色主题视图（通过 CDP 注入 localStorage）
 *
 * 依赖：Google Chrome（macOS）
 */

import { execSync } from "node:child_process";
import { existsSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const imgDir = join(__dirname, "..", "..", "docs", "images");

const BROWSER_CANDIDATES = [
  process.env.CHROME_BIN,
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
  "/Applications/Chromium.app/Contents/MacOS/Chromium"
].filter(Boolean);
const CHROME = BROWSER_CANDIDATES.find((candidate) => existsSync(candidate));
if (!CHROME) {
  console.error("未找到 Chrome / Edge / Chromium；可通过 CHROME_BIN 指定浏览器路径。");
  process.exit(1);
}

function argValue(flag) {
  const index = process.argv.indexOf(flag);
  return index >= 0 ? process.argv[index + 1] : "";
}

const BASE = (argValue("--base-url") || process.env.APP_BASE_URL || "http://localhost:3000").replace(/\/$/, "");
const PRINTER_ID = argValue("--printer-id") || process.env.PRINTER_ID || "";

if (!existsSync(imgDir)) mkdirSync(imgDir, { recursive: true });

function shot(url, out, { width = 1280, height = 800, mobile = false, dark = false, webgl = false } = {}) {
  // 通过 --virtual-time-budget 等待页面渲染，--force-color-profile 强制颜色
  const args = [
    `--headless=new`,
    `--no-sandbox`,
    `--hide-scrollbars`,
    `--force-color-profile=srgb`,
    `--window-size=${width},${height}`,
    `--virtual-time-budget=${webgl ? 12000 : 8000}`,
  ];
  if (webgl) {
    // 设备详情页的数字孪生需要 WebGL；headless 下用 SwiftShader。
    args.push(`--use-angle=swiftshader`, `--enable-webgl`, `--ignore-gpu-blocklist`, `--enable-unsafe-swiftshader`);
  } else {
    args.push(`--disable-gpu`);
  }

  if (dark) {
    // 通过 force-dark-color 并注入 prefers-color-scheme
    args.push(`--force-dark-color`);
  }

  // 用 user-agent 模拟移动端，触发移动端布局（但 Tailwind 是按窗口宽度响应式，
  // 所以 window-size=375 已经足够触发 md: 断点以下的移动端布局）
  if (mobile) {
    args.push(
      `--user-agent="Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"`
    );
  }

  args.push(`--screenshot=${out}`);
  args.push(url);

  console.log(
    `  shooting ${out} (${width}x${height}${mobile ? " mobile" : ""}${dark ? " dark" : ""}${webgl ? " webgl" : ""})...`
  );
  try {
    execSync(`"${CHROME}" ${args.join(" ")}`, { stdio: "pipe", timeout: 60000 });
    if (existsSync(out)) {
      const size = execSync(`stat -f%z "${out}"`).toString().trim();
      console.log(`    ✓ ${out} (${size} bytes)`);
    } else {
      console.log(`    ✗ not generated`);
    }
  } catch (e) {
    console.log(`    ✗ failed: ${e.message?.slice(0, 100)}`);
  }
}

// 暗色主题注入脚本：通过 Chrome 的 --data-path 预设 localStorage 不方便，
// 改用 URL 访问 + 短暂等待的方式。但 next-themes 首次访问走 system，
// 无法直接截暗色。我们改用一个 trick：先截移动端（亮色）展示 Tab Bar。

console.log("截取新功能截图：");

// 1. 移动端仪表盘（375x812，展示底部 Tab Bar + 响应式布局）
shot(`${BASE}/`, join(imgDir, "mobile-dashboard.png"), {
  width: 375,
  height: 812,
  mobile: true
});

// 2. 移动端打印机页（展示扫描按钮 + 移动端布局）
shot(`${BASE}/printers`, join(imgDir, "mobile-printers.png"), {
  width: 375,
  height: 812,
  mobile: true
});

// 3. 移动端库存页（展示 OCR 按钮 + 移动端布局）
shot(`${BASE}/stocks`, join(imgDir, "mobile-stocks.png"), {
  width: 375,
  height: 812,
  mobile: true
});

// 4. 桌面端打印机页（展示新增的「扫描局域网」按钮）
shot(`${BASE}/printers`, join(imgDir, "printers-v2.png"), {
  width: 1280,
  height: 800
});

// 5. 桌面端库存页（展示新增的「拍照识别」按钮）
shot(`${BASE}/stocks`, join(imgDir, "stocks-v2.png"), {
  width: 1280,
  height: 800
});

// 6-9. 生产模块（T7-7 截图补齐）
shot(`${BASE}/production`, join(imgDir, "production.png"), {
  width: 1280,
  height: 900
});

shot(`${BASE}/production/merge`, join(imgDir, "production-merge.png"), {
  width: 1280,
  height: 1000
});

shot(`${BASE}/production/gcodes`, join(imgDir, "production-gcodes.png"), {
  width: 1280,
  height: 1000
});

shot(`${BASE}/production/parts`, join(imgDir, "production-parts.png"), {
  width: 1280,
  height: 1100
});

// 10. 设备详情页（可选）：传入 --printer-id <uuid> 或 PRINTER_ID，使用演示/测试设备
if (PRINTER_ID) {
  shot(`${BASE}/printers/${encodeURIComponent(PRINTER_ID)}`, join(imgDir, "printer-detail.png"), {
    width: 1280,
    height: 1100,
    webgl: true
  });
} else {
  console.log("  跳过设备详情截图：传入 --printer-id <uuid> 或设置 PRINTER_ID");
}

console.log("\n截图完成。");
console.log("注：截图脚本使用本地演示数据；真实设备联调截图需在有设备的环境中另行确认。");
