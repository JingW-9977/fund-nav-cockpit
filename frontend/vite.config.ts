import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// React SPA 挂在根路径 /;dev 与 prod 都用 base=/,与 react-router basename 对齐。
// 后端共享路径(鉴权/CSRF/登录页/静态登录资源)经 proxy 透到本地 FastAPI。
//
// dev 后端按 README 命令起:`python run_server.py start --no-ssl`(HTTP 127.0.0.1:8765,免证书),
// 与下面的默认目标对齐 —— run_server.py 默认开 SSL,若坚持用默认 SSL 启动,设环境变量
// FC_DEV_BACKEND=https://127.0.0.1:8765 再 `npm run dev`(proxy secure:false 容忍自签证书)。
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'FC_')
  const backend = env.FC_DEV_BACKEND || 'http://127.0.0.1:8765'
  // changeOrigin 必须为 false:保留原始 Host(localhost:5173),让后端 request.url.netloc
  // 与浏览器 Origin 一致。否则 changeOrigin:true 会把 Host 改成后端 127.0.0.1:8765,
  // 触发 verify_login_origin / verify_csrf 的 Origin 校验 403(登录及所有 POST 写操作)。
  const proxied = (path: string) => ({
    [path]: { target: backend, changeOrigin: false, secure: false },
  })

  return {
    base: '/',
    plugins: [react()],
    server: {
      port: 5173,
      proxy: {
        ...proxied('/api'),
        ...proxied('/login'),
        ...proxied('/static'),
        ...proxied('/healthz'),
      },
    },
    build: {
      outDir: 'dist',
      sourcemap: false,
    },
  }
})
