// v1.6.30:样式坏味道静态门禁 — 轻量、纯 node、零第三方依赖。
// 把"别新增样式坏味道"从口头约定固化成机器断言;cwd 由 import.meta.url 推导,
// 无论 npm 从哪起都指向 frontend/(参照同目录 check-dist.mjs)。
//
// 范围刻意收敛到两类"可稳定零误报"的检查 —— 门禁对【当前代码树】零命中 green,
// 否则一上来就红会被绕过失去意义。颜色这一面诚实裁剪(见下):
//
//   检查1 — src/*.tsx 静态内联样式:style={{ ... }} 内全是静态字面量(纯字符串/
//           数字、无任何变量/标识符/模板插值/三元/函数调用)的写法报错,提示改
//           className。数据驱动内联样式(含变量,如 background: d.color)放行。
//   检查2 — src/styles/*.css 裸 z-index:z-index: 值为裸数字(非 var(--z-...))报错,
//           提示改 var(--z-...)。表格 sticky 的局部小值(th/列冻结角)按文件+值精确
//           allowlist 放行。--z-xxx 自定义属性"定义处"(tokens.css)不在范围。
//   检查3 — 颜色:★ 本轮 defer ★。CSS 全量禁裸颜色误报极高 —— tokens.css 本就是
//           颜色定义处,大量 rgba 阴影/辉光(--app-bg 双径向辉光、--shadow-* 投影、
//           --skel-* 骨架扫光)是有意设计,需人工 curate allowlist 才能零误报。本轮
//           不做 CSS 颜色门禁。src/*.tsx 内联样式里的裸颜色这一窄面其实已被检查1
//           覆盖(静态字面量颜色 = 静态内联样式,会被检查1 拦下),故无需单独成项。
//   检查4 — 未定义的 CSS 变量:src/styles/*.css 与 src/*.tsx 里 var(--x) 引用的变量,
//           必须在 src/styles/*.css 声明(--x: …)或由 tsx 内联样式以 '--x' 键写入。
//           未定义变量在计算期失效,font-size 等可继承属性会静默回落为父级值
//           (v1.12.9 的 --fs-xs:日期副行实际按父级 13px 渲染,测试与构建均无报错)。

import { readFileSync, readdirSync, statSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

// scripts/ 的父目录即 frontend/
const frontendDir = dirname(dirname(fileURLToPath(import.meta.url)))
const srcDir = join(frontendDir, 'src')
const stylesDir = join(srcDir, 'styles')

// ── 收集违规;非空即非零退出 ─────────────────────────────────────────────────
/** @type {{file: string, line: number, text: string, hint: string}[]} */
const violations = []

function report(absFile, lineNo, text, hint) {
  violations.push({ file: relative(frontendDir, absFile), line: lineNo, text: text.trim(), hint })
}

// 递归列出某目录下指定后缀的文件(纯 node,跨平台)
function walk(dir, ext, out = []) {
  for (const entry of readdirSync(dir)) {
    const p = join(dir, entry)
    const st = statSync(p)
    if (st.isDirectory()) walk(p, ext, out)
    else if (entry.endsWith(ext)) out.push(p)
  }
  return out
}

// ── 检查1:src/*.tsx 静态内联样式 ───────────────────────────────────────────
//   命中 style={{ ... }},取大括号内全文,判断是否"全静态字面量"。
//   全静态判据:把所有字符串字面量('...'/"...")、数字、CSS 属性键名、标点剥掉后,
//   若残留任何标识符/模板反引号/插值/运算符,则视为数据驱动 → 放行;否则报错。
//
//   ☂ allowlist(检查1):当前为空 —— 全树静态内联样式已清零(useConfirmDialog 的
//     提示文案改用 .confirm-msg;SettingsModal 的文件输入隐藏从 display:'none' 内联
//     样式改用 HTML hidden 属性)。机制保留以备将来确有不可避免的静态内联样式时,
//     按 文件+片段 精确放行。
const INLINE_STYLE_ALLOWLIST = [
  // 形如 { file: 'src/.../X.tsx', snippet: "display: 'none'" };当前为空(全树已清零)。
]

// 判断一段 style 双大括号内文本是否"全静态字面量"(无变量/插值/三元/函数调用)
function isStaticInlineStyle(inner) {
  // 1. 含模板反引号 → 模板插值,数据驱动
  if (inner.includes('`')) return false
  // 2. 把所有字符串字面量整体替换为占位,避免字符串内的字母被当作标识符
  const noStrings = inner.replace(/'[^']*'/g, '§').replace(/"[^"]*"/g, '§')
  // 3. 剥掉 CSS 属性键(标识符紧跟冒号,如 display:、strokeDashoffset:)
  //    键名是合法静态成分,不应被当作"变量"。剥键后只剩值部分。
  const noKeys = noStrings.replace(/[A-Za-z_$][\w$]*\s*:/g, '')
  // 4. 残留里若还有标识符(字母/下划线/$ 开头的词),即引用了变量/常量/函数 →
  //    数据驱动,放行。RING_C、d、color、fraction 等都会在此命中。
  if (/[A-Za-z_$]/.test(noKeys)) return false
  // 5. 走到这里:值部分只剩数字/占位符/标点 → 全静态字面量,报错。
  return true
}

for (const file of walk(srcDir, '.tsx')) {
  const lines = readFileSync(file, 'utf8').split('\n')
  const rel = relative(frontendDir, file)
  lines.forEach((line, idx) => {
    // 逐行扫 style={{ ... }};用非贪婪截到本行内成对的 }}(内联样式惯例单行写)
    const re = /style=\{\{(.*?)\}\}/g
    let m
    while ((m = re.exec(line)) !== null) {
      const inner = m[1]
      if (!isStaticInlineStyle(inner)) continue // 数据驱动 → 放行
      // 静态字面量:先查 allowlist
      const allowed = INLINE_STYLE_ALLOWLIST.some(
        (a) => a.file === rel && inner.includes(a.snippet),
      )
      if (allowed) continue
      report(
        file,
        idx + 1,
        line,
        '静态内联样式(无变量),请改用 className + CSS 类(样式集中、可复用、可主题切换)',
      )
    }
  })
}

// ── 检查2:src/styles/*.css 裸 z-index ──────────────────────────────────────
//   命中属性 z-index: 其值以裸数字开头(非 var(--z-...)/calc(...))。
//   tokens.css 里 --z-header: 10 这类是 token 定义(属性名是 --z-xxx,不是 z-index),
//   正则锚定属性名恰为 z-index 故天然不命中。
//
//   ☂ allowlist(永久):funds-table.css 表格 sticky 的局部小值 —— th 表头(z2)、
//     sticky 列 col-act(td z1 / th z3)、列配置/搜索下拉内部 sticky hint(z1)。
//     这些是表格内部 flow 的相对叠放(角格压 sticky 行/列),与全站 z 分层无关,
//     做成 var(--z-...) 反而把局部细节拉到全局 token,语义错位。按 文件+值 精确放行。
const ZINDEX_ALLOWLIST = [
  // funds-table.css 表格内部 sticky 局部小值(见上方说明),按行号无关、文件+值匹配
  { file: 'src/styles/funds-table.css', values: [1, 2, 3] },
]

// 属性 z-index: 后跟值。值首字符是数字(允许前导符号/空白)即裸数字;
// var(...) / calc(...) 以字母开头,不命中。用 [^;{}]+ 截到分号或块边界。
const Z_RE = /(^|[\s;{])z-index\s*:\s*([^;{}]+)/gi

for (const file of walk(stylesDir, '.css')) {
  const lines = readFileSync(file, 'utf8').split('\n')
  const rel = relative(frontendDir, file)
  lines.forEach((line, idx) => {
    let m
    Z_RE.lastIndex = 0
    while ((m = Z_RE.exec(line)) !== null) {
      const value = m[2].trim()
      // 裸数字判据:整段值是纯整数(可带正负号)。var()/calc()/含字母的不算。
      if (!/^[+-]?\d+$/.test(value)) continue
      const num = parseInt(value, 10)
      const allowed = ZINDEX_ALLOWLIST.some(
        (a) => a.file === rel && a.values.includes(num),
      )
      if (allowed) continue
      report(
        file,
        idx + 1,
        line,
        `裸 z-index 数值 ${value},请改用 var(--z-...) 分层 token(tokens.css 定义)`,
      )
    }
  })
}

// ── 检查4:未定义的 CSS 变量 ─────────────────────────────────────────────────
//   定义来源:CSS 声明 `--x:`;tsx 数据驱动内联样式 `{ '--x': … }`(如行情条 --mkt-dur)。
//   回退写法 var(--a, var(--b)) 的 --b 同样要求已定义 —— 回退链本身也不该指向空变量。
const definedVars = new Set()
for (const file of walk(stylesDir, '.css')) {
  for (const m of readFileSync(file, 'utf8').matchAll(/(--[\w-]+)\s*:/g)) definedVars.add(m[1])
}
for (const file of walk(srcDir, '.tsx')) {
  for (const m of readFileSync(file, 'utf8').matchAll(/['"](--[\w-]+)['"]\s*:/g)) definedVars.add(m[1])
}
for (const file of [...walk(stylesDir, '.css'), ...walk(srcDir, '.tsx')]) {
  const lines = readFileSync(file, 'utf8').split('\n')
  lines.forEach((line, idx) => {
    for (const m of line.matchAll(/var\(\s*(--[\w-]+)/g)) {
      if (definedVars.has(m[1])) continue
      report(file, idx + 1, line, `引用了未定义的 CSS 变量 ${m[1]},请在 tokens.css 定义或改用已有 token`)
    }
  })
}

// ── 输出 ─────────────────────────────────────────────────────────────────────
if (violations.length > 0) {
  console.error(`✗ 样式门禁未通过(${violations.length} 处):\n`)
  for (const v of violations) {
    console.error(`  ${v.file}:${v.line}: ${v.text}`)
    console.error(`    → ${v.hint}\n`)
  }
  process.exit(1)
}

console.log('✓ 样式门禁通过(静态内联样式 0、裸 z-index 0、未定义 CSS 变量 0;CSS 颜色门禁本轮 defer)')
process.exit(0)
