// v1.6.27:清测试产物(当初为 WSL-linux + Win11 共用 node_modules 而写;2026-10 起只在 WSL 运行)。
// 只删 test-results/ 与 playwright-report/ 两个目录;cwd 由 import.meta.url 推导。
// ☠ 绝不碰 .venv / node_modules / dist / certs — 仅这两个产物目录。
import { existsSync, rmSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

// scripts/ 的父目录即 frontend/
const frontendDir = dirname(dirname(fileURLToPath(import.meta.url)))

// 白名单:仅这两个目录,写死不接受外部入参,杜绝误删
const targets = ['test-results', 'playwright-report']

for (const name of targets) {
  const dir = join(frontendDir, name)
  if (existsSync(dir)) {
    // recursive 递归删整个目录;force 容忍并发删/权限抖动不抛
    rmSync(dir, { recursive: true, force: true })
    console.log(`已删除 ${name}/`)
  } else {
    console.log(`跳过 ${name}/(本就不存在)`)
  }
}
