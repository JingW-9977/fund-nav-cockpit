# 系统架构

浏览器使用 React 单页应用。开发时 Vite 代理请求，构建后由 FastAPI 提供静态资源。

web/routes/ 负责权限校验和接口，web/services/ 组织业务操作。core/ 负责行情、估值、金额和文件存储。常规部署使用单个应用 worker。
