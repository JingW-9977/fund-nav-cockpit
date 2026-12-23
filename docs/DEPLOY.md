# 安装与部署

本地安装步骤见根目录 README.md。生产实例需要自己的域名、TLS 证书、备份位置和服务配置。scripts/nginx/ 与 scripts/systemd/ 提供配置模板。

部署脚本要求操作者设置 FC_DEPLOY_HOST。先核对实际目标和备份，再执行部署。服务启动后可使用 /healthz 和 /readyz 检查状态与就绪条件。

## 发布验证

独立部署本项目时，正式发布入口为 `bash scripts/release_verify.sh`，排障可加 `--verbose`。若所在仓库规定了统一发布入口，首次验证和失败后重试都从该入口启动，保留额外的前置检查。

验证前确认工作区干净、本机没有运行中的数据写入服务。完整验证通过后生成绑定提交、文件树和前端构建产物的验证戳。`--assume-verified` 校验失败时会停止部署，排除原因后重新执行完整验证。直接运行 `verify_all.py --release` 不写验证戳。

## 9.1 中国交易日历维护

12 月起验证要求覆盖次年。先运行 `.venv/bin/python scripts/refresh_calendar.py --check` 核对覆盖年份。
上游发布年度数据后更新依赖与锁文件。若官方通知已发布而上游尚缺，按 `core/cn_calendar_overlay.py` 的格式录入整年覆盖层，并用 `tests/test_cn_calendar_overlay.py` 核对。
上游追平后先逐日比对再移除对应覆盖。发布前重跑完整验证，部署后复核年份。
