// v1.6.27:统一验证入口(当初为 WSL-linux + Win11 共用 node_modules 而写;2026-10 起只在 WSL 运行)。
// 用 process.execPath(当前 node 二进制)直接跑各工具的 JS 入口,绕开 .cmd/.exe
// 的平台分叉;cwd 由 import.meta.url 推导,无论 npm 从哪起都指向 frontend/。
// v1.6.28:加 --quick 分层 — quick 跳过 mobile-chrome 那步,full(默认/无参)四步全跑。
import { spawnSync } from 'node:child_process'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

// scripts/ 的父目录即 frontend/
const frontendDir = dirname(dirname(fileURLToPath(import.meta.url)))

// 本脚本自己的 --quick 保持兼容:tsc + vitest + desktop-chrome(跳过 mobile-chrome)。
// 仓库级 `verify_all.py --quick` 是更轻的阶段门禁，只跑 check-styles + tsc + vitest。
const quick = process.argv.slice(2).includes('--quick')

// v1.6.30:样式坏味道静态门禁 — 放在 steps 循环【之前】无条件先单独跑一次。
// 它最快(纯静态读文件、零依赖)、最该最先挡;失败即退出,不浪费后面 tsc/vitest/e2e
// 的时间。不进 steps 数组 —— 避免改动 quick 的 slice(0,3) 语义(full/quick 仍指 tsc/
// vitest/e2e 那几步)。
console.log('\n===== verify ▶ 0/_ check-styles(静态样式门禁) =====')
{
  const r = spawnSync(process.execPath, [join(frontendDir, 'scripts/check-styles.mjs')], {
    cwd: frontendDir,
    stdio: 'inherit',
  })
  if (r.error || r.status !== 0) {
    console.error('\n===== verify ✗ FAIL check-styles =====')
    if (r.error) console.error(r.error.message)
    process.exit(r.status || 1)
  }
}

// full 四步按序:tsc 类型检查 → vitest 单测 → e2e 桌面 → e2e 移动
const fullSteps = [
  { name: 'tsc --noEmit', entry: 'node_modules/typescript/bin/tsc', args: ['--noEmit'] },
  { name: 'vitest run src e2e/fixtures', entry: 'node_modules/vitest/vitest.mjs', args: ['run', 'src', 'e2e/fixtures'] },
  { name: 'e2e desktop-chrome', entry: 'node_modules/@playwright/test/cli.js', args: ['test', '--project=desktop-chrome'] },
  { name: 'e2e mobile-chrome', entry: 'node_modules/@playwright/test/cli.js', args: ['test', '--project=mobile-chrome'] },
]

// quick 砍掉最后一步(mobile-chrome);full 全保留
const steps = quick ? fullSteps.slice(0, 3) : fullSteps
const total = steps.length

let i = 0
for (const step of steps) {
  i += 1
  console.log(`\n===== verify ▶ ${i}/${total} ${step.name} =====`)
  // stdio:'inherit' 让子进程输出直通终端;execPath + JS 入口 = 零平台分支
  const result = spawnSync(process.execPath, [join(frontendDir, step.entry), ...step.args], {
    cwd: frontendDir,
    stdio: 'inherit',
  })
  // 首个失败即中断整条链(error = 起不来;status !== 0 = 跑了但挂了)
  if (result.error || result.status !== 0) {
    console.error(`\n===== verify ✗ FAIL ${i}/${total} ${step.name} =====`)
    if (result.error) console.error(result.error.message)
    process.exit(result.status || 1)
  }
}

if (quick) {
  console.log('\n★ verify 全部通过 (quick:tsc + vitest + e2e desktop)')
  console.log('提醒:quick 跳过 mobile-chrome,发版前请跑 verify:full')
} else {
  console.log('\n★ verify 全部通过 (tsc + vitest + e2e desktop + e2e mobile)')
}
// 测试全无头/mock,不替代 dist/ — uvicorn mount 的是 frontend/dist/ 而非源码,
 
console.log("提醒:浏览器/部署验证前仍须跑 `npm run build`(uvicorn mount 的是 dist/ 不是源码)")
