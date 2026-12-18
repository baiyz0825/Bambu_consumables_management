import { defineConfig } from "vitest/config";

/**
 * Vitest 配置（T0-4 前端测试基建）：
 * - 本期只做纯函数测试（state-mapping / timeline），node 环境即可，不引入 jsdom；
 * - 不改 next 构建：next build 不读取此文件，vitest 也不读取 next 配置。
 */
export default defineConfig({
  environment: "node",
  include: ["tests/**/*.test.js"],
  // 业务源码（components/ 下 .js）含 JSX；Next 用 SWC 编译不受影响，
  // 这里仅给 vitest 的 esbuild 管道加 jsx loader，不改业务代码。
  esbuild: {
    loader: "jsx",
    include: /components\/.*\.js$/,
    // 必须显式置空：vite 的 esbuild 插件默认 exclude /\.js$/（只转 .ts/.jsx 等）
    exclude: []
  }
});
