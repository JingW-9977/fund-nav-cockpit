# 安装与部署

本地安装步骤见根目录 README.md。生产实例需要自己的域名、TLS 证书、备份位置和服务配置。scripts/nginx/ 与 scripts/systemd/ 提供配置模板。

部署脚本要求操作者设置 FC_DEPLOY_HOST。先核对实际目标和备份，再执行部署。服务启动后可使用 /healthz 和 /readyz 检查状态与就绪条件。
