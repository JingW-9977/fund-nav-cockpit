// v1.6.30:dist 产物解析的共享源 —— check-dist.mjs(静态断言)与 dist-smoke.mjs
// (动态冒烟)此前各自维护一份「从 index.html 解析 assets/*.js|*.css 引用」的同款
// 正则与 exec 循环(dist-smoke 注释已自承「与 check-dist.mjs 同款正则」)。两处一旦
// 漂移,静态/动态断言就对不上 —— 把那条 attrRe 正则收口到这里只此一处,两脚本统一
// import,从根上消除重复。
//
// 纯 node、跨平台、零第三方依赖:只导出纯函数 / 常量,不读盘不起进程,调用方各自决定
// 拿到原始匹配路径后怎么用(check-dist 去前导斜杠取相对 dist 路径;dist-smoke 保留斜杠
// 当 HTTP 路径)。

// index.html 引用 assets/*.js|*.css 的属性正则:
//   Vite 产物形如:
//     <script type="module" crossorigin src="/assets/index-DvktWQRf.js"></script>
//     <link rel="stylesheet" crossorigin href="/assets/index-VupknzXg.css">
//   只认 assets/ 下带 hash 的 .js / .css(忽略 /icon.svg、/manifest.webmanifest 等
//   非 assets 资源)。按属性匹配:src="..." 或 href="..."(单双引号皆容),路径含
//   assets/ 且以 .js|.css 结尾。
const ASSET_ATTR_RE = /(?:src|href)\s*=\s*["']([^"']*\/assets\/[^"']+\.(?:js|css))["']/gi

// React SPA 挂载点 <div id="root"> 的正则:check-dist(grep 静态 HTML)与
// dist-smoke(grep HTTP 返回的 body)都用到。属性顺序/引号风格可变
// (id="root" / id='root' / 含其它属性),按属性匹配,容双单引号。
// 注:此处不带 g 标志,供 .test() 使用即可。
export const rootDivRe = /<div\b[^>]*\bid\s*=\s*["']root["'][^>]*>/i

// 解析 index.html 里所有 assets/*.js|*.css 引用,返回「原始匹配路径」数组
// (即正则捕获组 m[1] 原值,不做斜杠归一化 —— 是否去前导斜杠交给调用方)。
// 已去重(同一资源被多次引用只返回一次)。
export function parseAssetRefs(html) {
  const refs = new Set()
  // 每次调用重置 lastIndex:ASSET_ATTR_RE 带 g 标志,跨调用复用同一正则对象
  // 时 exec 会从上次位置续扫,这里显式归零保证每次都从头匹配。
  ASSET_ATTR_RE.lastIndex = 0
  let m
  while ((m = ASSET_ATTR_RE.exec(html)) !== null) {
    refs.add(m[1])
  }
  return [...refs]
}
