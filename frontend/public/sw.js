// Fund Cockpit Service Worker(手写,极简)。
// 目标:让应用可安装为 PWA + 加速重复加载。只缓存内容指纹化的不可变静态资源
// (/assets/*,文件名带 hash,变更即换名 → cache-first 永远安全)。
// 导航请求、/api/*、登录页等一律放行走网络,绝不缓存 → 完全尊重后端鉴权与实时数据。
const CACHE = 'fc-assets-v2'
const MAX_ASSET_ENTRIES = 40

self.addEventListener('install', () => {
  self.skipWaiting() // 新 SW 立即进入 active,不等旧标签页关闭
})

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys()
    await Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))) // 清理旧版本缓存
    await self.clients.claim()
  })())
})

self.addEventListener('fetch', (event) => {
  const req = event.request
  if (req.method !== 'GET') return
  let url
  try { url = new URL(req.url) } catch { return }
  // 只接管同源、指纹化静态资源(/assets/*)的 GET;其余交给浏览器默认(走网络)
  if (url.origin !== self.location.origin || !url.pathname.startsWith('/assets/')) return
  event.respondWith((async () => {
    const cache = await caches.open(CACHE)
    const cached = await cache.match(req)
    if (cached) return cached
    const resp = await fetch(req)
    // 只缓存成功的同源完整响应(排除 206/4xx/5xx/opaque)
    if (resp && resp.status === 200 && resp.type === 'basic') {
      try {
        await cache.put(req, resp.clone())
        // hash 资源换名后旧文件不会再命中；限制条目数，避免同一 cache 跨版本无限累积。
        const keys = await cache.keys()
        if (keys.length > MAX_ASSET_ENTRIES) {
          await Promise.all(keys.slice(0, keys.length - MAX_ASSET_ENTRIES).map((old) => cache.delete(old)))
        }
      } catch { /* 缓存配额/存储失败不应让已成功的网络响应变成页面加载失败 */ }
    }
    return resp
  })())
})
