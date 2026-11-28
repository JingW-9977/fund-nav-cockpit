import { defineConfig, devices } from '@playwright/test'

export default defineConfig({
  testDir: './e2e',
  // v1.6.29:只认 *.spec.ts 为 e2e。e2e/fixtures/scenarios.test.ts 是 vitest 纯函数单测
  // (import 'vitest'),playwright 默认 testMatch 含 *.test.ts 会误加载它 → "vitest imported
  // without running vitest command" 崩。两边对称分工:vitest 跑 *.test.ts,playwright 跑 *.spec.ts。
  testMatch: '**/*.spec.ts',
  outputDir: 'test-results',
  preserveOutput: 'failures-only', // v1.6.27:仅保留失败用例产物,passing 每轮自动清
  timeout: 30_000,
  fullyParallel: true,
  // 本机默认并发 4、CI 保持 2，均可由 PW_WORKERS 覆盖。2 的上限源于 v1.9.26 在旧 DrvFS 目录的
  // 超时复现；2026-10-11 在 WSL ext4 /opt/fund(8 核 / 8 GB)重测 4 并发，桌面与手机多轮全绿、
  // 两项合计由约 150 s 降到约 117 s。2026-11-21 起 GitHub 上已不跑 e2e（删除 Nightly E2E），
  // CI 分支保留给以后在核数少的机器上跑。
  workers: process.env.PW_WORKERS ? Number(process.env.PW_WORKERS) : process.env.CI ? 2 : 4,
  reporter: [['list'], ['html', { open: 'never' }]],
  use: {
    baseURL: 'http://127.0.0.1:5173',
    channel: 'chrome',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'off',
  },
  projects: [
    {
      name: 'desktop-chrome',
      use: {
        ...devices['Desktop Chrome'],
        viewport: { width: 1280, height: 900 },
      },
    },
    {
      name: 'mobile-chrome',
      use: {
        ...devices['Pixel 5'],
        viewport: { width: 390, height: 844 },
      },
    },
  ],
  webServer: {
    command: 'npm run dev -- --host 127.0.0.1',
    url: 'http://127.0.0.1:5173',
    // 默认起全新 Vite，避免复用遗留 dev server 让 e2e 对着旧代码假绿；本地明确提速时才 opt-in。
    reuseExistingServer: process.env.FC_E2E_REUSE_SERVER === '1',
    timeout: 120_000,
  },
})
