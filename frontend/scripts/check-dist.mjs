 
// 纯 node、跨平台、零第三方依赖;cwd 由 import.meta.url 推导,无论 npm 从哪起都指向 frontend/。
// 必须先 `npm run build` 产出 dist/;否则报错退出 1。
import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
// v1.6.30:解析 index.html 资源引用的正则收口到共享 helper(与 dist-smoke 同源)
import { parseAssetRefs, rootDivRe } from './lib/dist-assets.mjs'

// scripts/ 的父目录即 frontend/,再拼 dist/
const frontendDir = dirname(dirname(fileURLToPath(import.meta.url)))
const distDir = join(frontendDir, 'dist')

function fail(msg) {
  console.error(`✗ dist 产物检查未通过:${msg}`)
  process.exit(1)
}

// ── a. dist/index.html 必须存在 ─────────────────────────────────────────────
const indexPath = join(distDir, 'index.html')
if (!existsSync(indexPath)) {
  fail(`找不到 ${indexPath} — 先跑 \`npm run build\``)
}
const html = readFileSync(indexPath, 'utf8')

// ── b. 解析 index.html 引用的 assets/*.js | assets/*.css,逐个断言落盘 ──────
//   解析正则收口在 ./lib/dist-assets.mjs(parseAssetRefs),与 dist-smoke 同源。
//   parseAssetRefs 返回原始匹配路径(带前导 "/"),这里去掉前导 "/" 或 "./",取
//   相对 dist 的路径(index.html 与 assets/ 同在 dist 根)再断言落盘。
const assetRefs = new Set(parseAssetRefs(html).map((ref) => ref.replace(/^\.?\//, '')))

if (assetRefs.size === 0) {
  fail('index.html 未解析到任何 assets/*.js|*.css 引用(产物异常或解析假设失效)')
}

const missing = []
for (const ref of assetRefs) {
  if (!existsSync(join(distDir, ref))) missing.push(ref)
}
if (missing.length > 0) {
  fail(`index.html 引用的资源缺失:\n  ${missing.join('\n  ')}`)
}

// ── b1. index.html 至少引用 1 个 js + 1 个 css(v1.6.29 新增断言一)──────────
//   单页应用产物必有一个入口 JS chunk 与一个主 CSS;任一为 0 都说明 build
//   产物残缺(例如 CSS 被意外内联/丢失,或 JS 拆分失败)。
const jsRefs = [...assetRefs].filter((r) => r.endsWith('.js'))
const cssRefsForCount = [...assetRefs].filter((r) => r.endsWith('.css'))
if (jsRefs.length === 0) {
  fail('index.html 未引用任何 assets/*.js(入口脚本缺失,build 产物残缺)')
}
if (cssRefsForCount.length === 0) {
  fail('index.html 未引用任何 assets/*.css(主样式缺失,build 产物残缺)')
}

// ── b2. dist/assets/ 下每个 js/css 都必须被 index.html 引用(v1.6.29 新增断言二)──
//   防 orphan:assets/ 里落了 .js/.css 却没被 index.html 引到 —— 多半是上一版
 
//   排查 / 撑大产物)。只检 .js|.css,忽略 icon.svg / manifest 等静态资源。
//   注:仅扫 assets/ 顶层(Vite 默认把带 hash 的 chunk 全放这一层)。
const assetsDirForOrphan = join(distDir, 'assets')
if (existsSync(assetsDirForOrphan)) {
  const orphans = []
  for (const entry of readdirSync(assetsDirForOrphan)) {
    if (!/\.(?:js|css)$/.test(entry)) continue
    // index.html 里的引用形如 "assets/index-XXXX.js" —— 比对相对 dist 的路径
    const rel = `assets/${entry}`
    if (!assetRefs.has(rel)) orphans.push(rel)
  }
  if (orphans.length > 0) {
    fail(
      `dist/assets/ 存在未被 index.html 引用的多余资源(orphan,疑似 stale 产物):\n  ${orphans.join('\n  ')}`,
    )
  }
}

// ── b3. index.html 必须含挂载点 <div id="root">(v1.6.29 新增断言三)──────────
//   React SPA 挂在 id=root 的容器上;缺挂载点 = 页面白屏。属性顺序/引号风格
//   可变(id="root" / id='root' / 含其它属性),正则按属性匹配,容双单引号。
//   v1.6.30:rootDivRe 收口到共享 helper(与 dist-smoke 同源)。
if (!rootDivRe.test(html)) {
  fail('index.html 未找到挂载点 <div id="root">(SPA 容器缺失,页面会白屏)')
}

// ── c. 主 CSS 必须含全部 11 个设计 token(打包后自定义属性名保留原文,grep 字面量即可)──
//   7 个 z-index 层级 token + 4 个触控热区 token。
//   注:--tap-lg/--tap-sm/--tap-icon 都含子串 "--tap",故 --tap 单独用 "--tap:"(带冒号定义形式)
//   匹配,避免被前缀变体误判命中。其余 token 名本身唯一,直接字面量包含即可。
const cssRefs = [...assetRefs].filter((r) => r.endsWith('.css'))
if (cssRefs.length === 0) {
  fail('index.html 未引用任何 assets/*.css(找不到主 CSS,无法校验 token)')
}
// 把所有被引用的 CSS 拼起来一起 grep(通常只有一个主 CSS,稳妥起见全读)
const cssText = cssRefs.map((r) => readFileSync(join(distDir, r), 'utf8')).join('\n')

const zTokens = ['--z-header', '--z-mobilebar', '--z-drawer', '--z-popover', '--z-modal', '--z-dropdown', '--z-toast']
const tapTokens = ['--tap-lg', '--tap:', '--tap-sm', '--tap-icon']

const missingTokens = []
for (const tok of [...zTokens, ...tapTokens]) {
  if (!cssText.includes(tok)) missingTokens.push(tok === '--tap:' ? '--tap' : tok)
}
if (missingTokens.length > 0) {
  fail(`主 CSS 缺少 token 定义:${missingTokens.join('、')}`)
}

// ── d. 全过 ─────────────────────────────────────────────────────────────────
console.log(
  `✓ dist 产物检查通过(${assetRefs.size} 个资源[${jsRefs.length} js + ${cssRefsForCount.length} css]` +
    `、无 orphan、挂载点就位、11 个 token 就位)`,
)
// readdirSync 仅用于在缺失时给更可读的诊断(此处全过,列一下 assets/ 实际内容便于核对)
const assetsDir = join(distDir, 'assets')
if (existsSync(assetsDir)) {
  console.log(`  assets/: ${readdirSync(assetsDir).join(', ')}`)
}
process.exit(0)
