import ts from 'typescript'
import { expect, test } from 'vitest'

const feature = /advi(?:ce|sor|ser)|rebalance|portfolio[_-]?health|组合健康|再平衡|顾问/i
const banned = /必须|请|禁止|禁买|禁卖|暂停|不允许|block_until|forbid_/
const login = /^请(?:先|重新)?登录[。！!]?$/

function violations(path: string, source: string): string[] {
  const file = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, true)
  const failures: string[] = []
  function visit(node: ts.Node) {
    if (ts.isThrowStatement(node)) return
    if (ts.isStringLiteralLike(node) || ts.isJsxText(node) || ts.isTemplateLiteralToken(node)) {
      const text = node.text.trim()
      const hit = banned.exec(text)
      if (hit && !login.test(text)) {
        const { line } = file.getLineAndCharacterOfPosition(node.getStart(file))
        failures.push(`${path}:${line + 1} 顾问文案含「${hit[0]}」，请改为描述当前情况或提出建议`)
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(file)
  return failures
}

test('顾问功能不以指令文案阻断操作', () => {
  const files = ts.sys.readDirectory('src', ['.tsx', '.ts', '.js', '.jsx'], ['**/__tests__/**'])
  expect(files.length).toBeGreaterThan(0)
  const failures: string[] = []
  for (const path of files) {
    if (!feature.test(path) || /\.(test|spec)\.[jt]sx?$/.test(path)) continue
    const source = ts.sys.readFile(path)
    if (source === undefined) throw new Error(`无法读取 ${path}`)
    failures.push(...violations(path, source))
  }
  expect(failures).toEqual([])
})

test('识别插值两侧和属性里的顾问文案，忽略注释及普通登录提示', () => {
  const hits = violations('Advice.tsx', 'const x = <p title="禁买">请{user}暂停买入</p>')
  expect(hits).toHaveLength(3)
  for (const word of ['禁买', '请', '暂停']) expect(hits.join(' ')).toContain(`「${word}」`)
  expect(violations('Advisor.ts', 'const x = `当前${name}不允许操作`')).toHaveLength(1)
  expect(violations('Advice.tsx', 'const x = () => // 禁买\n <p>当前{/* 禁卖 */}</p>')).toEqual([])
  expect(violations('Advice.ts', 'const hint = "请先登录"')).toEqual([])
})
