// v1.6.29:dist 冒烟 — 起 `vite preview` 真服 dist/,HTTP 拉一遍主页 + 引用资源。
//
// 与 check-dist.mjs 的分工:check-dist 是「静态」断言(文件落盘 + 字面量 grep),
// 本脚本是「动态」断言 —— 真的把 dist/ 端起来,经 HTTP 取根路径与每个 asset,
// 断 200 + 主页含挂载点。能逮到「文件在但服务起不来 / 路由 base 配错 / asset
// 路径 404」这类静态检查照不到的回归。
//
// 纯 node、跨平台、零第三方依赖:
//   - 用 process.execPath(当前 node 二进制)跑 node_modules/vite/bin/vite.js,
//     绕开 .cmd/.exe 的平台分叉(同 verify.mjs 的做法)。
//   - cwd 由 import.meta.url 推导,无论 npm 从哪起都指向 frontend/。
//   - 全程用内置 fetch(node ≥18)/ child_process,不引任何包。
//
// 端口与进程:
//   - 端口可覆盖(v1.6.30):优先 CLI --port=NNNN / --port NNNN,其次环境变量
//     FC_DIST_SMOKE_PORT,默认 4173。配合 --strictPort:端口被占即让 vite 直接
//     失败(不静默换口,否则我们 poll 的口和它实际监听的口对不上)。该口已占就
//     换个口跑或先腾出。
//   - preview 子进程在每条出口都 kill:成功(.then)/ 断言失败(fail() 内)/
//     意外异常(.catch)/ 被中断(SIGINT/SIGTERM handler)四条路径全覆盖,
//     绝不留守进程占口。SIGTERM 优先,拿不到就靠进程退出兜底。
//
// out of scope(脚本无凭据,不在这里覆盖):
//   - 真实后端 / 登录态 / API 数据 —— preview 只服静态 dist/,/api 会 404,
//     这是预期。要验真实数据流走 e2e(playwright,对接 dev server + mock/proxy)
 
import { spawn } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
// v1.6.30:解析 index.html 资源引用 / 挂载点正则收口到共享 helper(与 check-dist 同源)
import { parseAssetRefs, rootDivRe } from './lib/dist-assets.mjs'

// scripts/ 的父目录即 frontend/
const frontendDir = dirname(dirname(fileURLToPath(import.meta.url)))
const distDir = join(frontendDir, 'dist')

// v1.6.30:端口参数化 —— 优先 CLI(--port=NNNN 或 --port NNNN),其次环境变量
//   FC_DIST_SMOKE_PORT,都没有则默认 4173。仍配 --strictPort(端口被占即失败,
//   不静默换口),BASE 与失败信息里的端口号都用解析后的实际 PORT。
function resolvePort() {
  const argv = process.argv.slice(2)
  let raw
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (a.startsWith('--port=')) {
      raw = a.slice('--port='.length) // --port=NNNN
    } else if (a === '--port') {
      raw = argv[i + 1] // --port NNNN(取下一个 token)
    }
  }
  if (raw === undefined) raw = process.env.FC_DIST_SMOKE_PORT // 退环境变量
  if (raw === undefined || raw === '') return 4173 // 都没有则默认
  const n = Number(raw)
  if (!Number.isInteger(n) || n < 1 || n > 65535) {
    console.error(
      `✗ dist 冒烟未通过:端口参数非法 "${raw}"(需 1–65535 的整数;` +
        `来源:--port 或环境变量 FC_DIST_SMOKE_PORT)`,
    )
    process.exit(1)
  }
  return n
}

const PORT = resolvePort()
const BASE = `http://127.0.0.1:${PORT}`
const READY_TIMEOUT_MS = 30_000 // 等 preview 监听就绪的上限
const POLL_INTERVAL_MS = 250 // 轮询间隔

// preview 子进程句柄 + 清理函数提前声明:fail() 在 main 内被调用时也要先 kill
// 子进程再 exit(1),否则 process.exit 会跳过下面的 finally/.catch,留守占口。
let preview
function killPreview() {
  if (!preview || preview.killed) return
  try {
    preview.kill('SIGTERM')
  } catch {
    // 进程可能已退出;忽略
  }
}

function fail(msg) {
  killPreview() // exit(1) 前先收子进程,异常路径也不留守
  console.error(`✗ dist 冒烟未通过:${msg}`)
  process.exit(1)
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

// ── 前置:dist/index.html 必须存在(先 build)──────────────────────────────────
const indexPath = join(distDir, 'index.html')
if (!existsSync(indexPath)) {
  fail(`找不到 ${indexPath} — 先跑 \`npm run build\``)
}
const html = readFileSync(indexPath, 'utf8')

// ── 解析 index.html 引用的 assets/*.js|*.css(收口到 ./lib/dist-assets.mjs,与 check-dist 同源)──
//   parseAssetRefs 返回原始匹配路径,保留前导 "/"(HTTP 路径),vite preview base=/
//   下资源就挂在 /assets/...,这里不做斜杠归一化直接当 HTTP 路径用。
const assetRefs = new Set(parseAssetRefs(html))
if (assetRefs.size === 0) {
  fail('index.html 未解析到任何 assets/*.js|*.css 引用(产物异常,先 build)')
}

// ── 起 vite preview ──────────────────────────────────────────────────────────
const viteBin = join(frontendDir, 'node_modules/vite/bin/vite.js')
if (!existsSync(viteBin)) {
  fail(`找不到 ${viteBin} — node_modules 未装好?`)
}

// 进程被中断(Ctrl+C / kill)时也清理子进程,别留守占口
process.on('SIGINT', () => {
  killPreview()
  process.exit(130)
})
process.on('SIGTERM', () => {
  killPreview()
  process.exit(143)
})

async function main() {
  // 显式 --host 127.0.0.1,与上面 BASE 一致:不写时 vite 监听 localhost,macOS 上 localhost 先解析成
  // IPv6 ::1,只监听 [::1] 而这里连 127.0.0.1,30 秒等不到就绪(e2e 的 dev server 同样显式写了 IPv4)。
  preview = spawn(
    process.execPath,
    [viteBin, 'preview', '--host', '127.0.0.1', '--port', String(PORT), '--strictPort'],
    {
      cwd: frontendDir,
      stdio: ['ignore', 'pipe', 'pipe'], // 收 stdout/stderr 便于失败诊断
    },
  )

  // 子进程若直接报错退出(如端口被占 + strictPort),记下来,poll 阶段据此早失败
  let exited = false
  let exitInfo = ''
  const stderrChunks = []
  preview.stdout?.on('data', () => {})
  preview.stderr?.on('data', (d) => stderrChunks.push(d.toString()))
  preview.on('exit', (code, signal) => {
    exited = true
    exitInfo = `code=${code} signal=${signal}`
  })

  // 轮询根路径直到 200(或超时);期间若子进程已退出,立即失败
  const deadline = Date.now() + READY_TIMEOUT_MS
  let ready = false
  while (Date.now() < deadline) {
    if (exited) {
      fail(
        `vite preview 启动即退出(${exitInfo})。可能端口 ${PORT} 被占(--strictPort)。\n` +
          `stderr:\n${stderrChunks.join('') || '(空)'}`,
      )
    }
    try {
      const res = await fetch(BASE + '/')
      if (res.status === 200) {
        ready = true
        break
      }
    } catch {
      // 还没起来,继续轮询
    }
    await sleep(POLL_INTERVAL_MS)
  }
  if (!ready) {
    fail(`等待 ${READY_TIMEOUT_MS}ms 后 ${BASE}/ 仍未就绪(preview 未监听 / 启动过慢)`)
  }

  // ── 断言 1:根路径 200 + body 含挂载点 <div id="root"> ─────────────────────
  const rootRes = await fetch(BASE + '/')
  if (rootRes.status !== 200) {
    fail(`GET / 期望 200,实得 ${rootRes.status}`)
  }
  const body = await rootRes.text()
  // v1.6.30:rootDivRe 收口到共享 helper(与 check-dist 同源)
  if (!rootDivRe.test(body)) {
    fail('GET / 返回的 HTML 不含挂载点 <div id="root">(壳渲染异常)')
  }

  // ── 断言 2:index.html 引用的每个 asset 都 200 ─────────────────────────────
  const bad = []
  for (const ref of assetRefs) {
    let status = 'ERR'
    try {
      const r = await fetch(BASE + ref)
      status = r.status
    } catch (e) {
      status = `ERR(${e?.message ?? e})`
    }
    if (status !== 200) bad.push(`${ref} → ${status}`)
  }
  if (bad.length > 0) {
    fail(`部分资源未能 200 取回:\n  ${bad.join('\n  ')}`)
  }

  console.log(
    `✓ dist 冒烟通过(${BASE}/ → 200 含挂载点;${assetRefs.size} 个资源全 200)`,
  )
}

// 无论成功/失败/异常,finally 里都 kill preview,绝不留守
main()
  .then(() => {
    killPreview()
    process.exit(0)
  })
  .catch((err) => {
    killPreview()
    // fail() 已 exit(1) 的不会走到这;这里兜底「非 fail() 抛出的意外」
    console.error(`✗ dist 冒烟未通过(意外异常):${err?.stack ?? err}`)
    process.exit(1)
  })
