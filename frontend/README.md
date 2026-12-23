# Fund Cockpit 前端(Vite + React + TS)

当前 React SPA 挂在根路径 `/`。除 `/api`、`/static`、`/assets` 外,其它路径登录后都由后端兜底返回同一个页面。

## 本地开发(HMR)

两个进程:

```bash
# 1) 后端(项目根)—— dev 用 HTTP,与 Vite proxy 默认目标对齐,免证书
#    注意:run_server.py 默认开 SSL,dev 必须显式 --no-ssl,否则 proxy(HTTP)连不上 HTTPS 后端
.venv/bin/python run_server.py start --no-ssl   # http://127.0.0.1:8765

# 2) 前端(本目录 frontend/)
npm ci                                        # 首次,按锁文件安装
npm run dev                                   # http://localhost:5173/
```

Vite 把 `/api`、`/login`、`/static`、`/healthz` 代理到后端(默认 `http://127.0.0.1:8765`),
免 CORS。

**若坚持用默认 SSL 启动后端**(`.venv/bin/python run_server.py start`,需 cert.pem/key.pem):
设环境变量再起 dev,proxy 已配 `secure:false` 容忍自签证书:

```bash
FC_DEV_BACKEND=https://127.0.0.1:8765 npm run dev
```

## 生产构建

```bash
npm run build        # tsc --noEmit + vite build → dist/
```

`dist/`、`node_modules/` 不入库(见 `.gitignore`)。部署:本地 build 后 rsync `frontend/dist`
到运行后端的主机,后端经 `/` 托管并挂载 `/assets`。该主机无需安装 Node。
