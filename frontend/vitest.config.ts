import { defineConfig } from 'vitest/config'

// vitest 默认会扫遍 *.test/*.spec.ts;e2e/*.spec.ts 是 Playwright 测试,
// 引用 @playwright/test 在 vitest runtime 会报 "did not expect test.describe()"。
// include = src/ 单测 + e2e/fixtures/ 的纯函数单测(scenarios.test.ts,v1.6.29);
// exclude 显式排掉所有 e2e/**/*.spec.ts(Playwright),fixtures 下只有 .test.ts 故安全纳入
// —— 注意不能用 '**/e2e/**' 排整个目录,否则 positional 参数也拉不回 fixtures 单测。
export default defineConfig({
  test: {
    include: ['src/**/*.{test,spec}.{ts,tsx}', 'e2e/fixtures/**/*.test.{ts,tsx}'],
    exclude: ['**/node_modules/**', '**/dist/**', 'e2e/**/*.spec.ts'],
  },
})
