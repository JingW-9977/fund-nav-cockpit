# Fund Cockpit · 基金驾驶舱

自托管的基金估值与持仓看板。盘中查看估算变化，官方净值公布后核算持有收益并记录估值误差。定投用于记账。

## 本地启动

以下步骤适用于 Linux、Python 3.14 和 Linux 版 Node.js。先从项目根目录创建隔离的 Python 环境。

    python3.14 -m venv .venv
    .venv/bin/python -m pip install --require-hashes -r requirements.lock

如果系统未提供 ensurepip 且已有 uv，可用以下两条命令完成同一安装。

    python3.14 -m venv --without-pip .venv
    uv pip install --python .venv/bin/python --require-hashes -r requirements.lock

构建前端，然后创建本地账户并启动服务。

    cd frontend
    npm ci
    npm run build
    cd ..
    .venv/bin/python scripts/create_user.py --user demo --role admin
    .venv/bin/python run_server.py start --no-ssl

开户命令会交互读取密码。浏览器打开 http://127.0.0.1:8765 登录。这个启动方式只监听本机回环地址。部署到其他主机时应配置 TLS。

开发前端时保持后端运行，在另一个终端进入 frontend 目录并运行 npm run dev。打开 Vite 显示的本机地址，登录和 API 请求会转到后端。

账户、流水和持仓保存在实例的 data 目录。外部行情功能需要网络和可用的数据源。

- [估值与收益口径](docs/LOGIC.md)
- [部署说明](docs/DEPLOY.md)
- [HTTP 接口](docs/API.md)
- [文档目录](docs/README.md)
