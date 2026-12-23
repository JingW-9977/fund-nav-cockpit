# 开发说明

## 目录结构

- `core/`：行情抓取、估值、金额计算与文件存储，不依赖 `web/`。
- `web/`：FastAPI 接口。`web/routes/` 负责权限校验与参数，`web/services/` 组织业务操作。
- `frontend/`：React 单页应用。构建产物 `frontend/dist/` 由后端直接提供。
- `scripts/`：开户、定时任务、部署与维护脚本，以及 nginx、systemd、cron 配置模板。
- `tests/`：后端测试。前端单元测试在 `frontend/src`，端到端测试在 `frontend/e2e`。
- `data/`：运行时数据，已被 `.gitignore` 忽略，不要提交。

依赖方向是单向的：`web` 调用 `core`，`core` 不引用 `web`。

## 环境

按 [README](../README.md) 的「本地启动」安装。Python 版本以 `.python-version` 为准，Python 依赖以 `requirements.lock` 为准；前端用 Node.js 24，安装用 `npm ci`。

## 常用命令

后端，在项目根目录运行：

    .venv/bin/python -m pytest tests/ -q
    .venv/bin/python -m pytest tests/test_money.py -q
    .venv/bin/python -m ruff check .
    .venv/bin/python -m bandit -r web core scripts -q --severity-level medium

前端，在 `frontend` 目录运行：

    npm run check-styles
    npm run typecheck
    npm test
    npm run build
    npx playwright test --project=desktop-chrome

按当前分支改动的范围挑选需要跑的检查：

    .venv/bin/python scripts/verify_all.py --changed

## 必须遵守的规矩

1. **测试只用虚构数据。** 基金代码用 99 开头的虚构代码（如 `991801`），金额、份额和日期都自己编，不从真实账户、截图或日志里抄。
2. **测试不联网，也不写真实数据目录。** `tests/conftest.py` 会拦下发往非本机地址的 `requests` 请求；测试写真实 `data/` 时会直接报错。新测试请用 `tmp_path` 和 mock。
3. **金额用十进制计算。** 使用 `core/money.py` 的 `Decimal` 工具，不用浮点数算钱。
4. **估值不计入持有收益。** 持有收益按最新官方净值、分红修正和交易成本[逐只计算](LOGIC.md#持有收益)。盘中估值只用于「今日预估」，不计入持有收益和收益日历。
5. **只跟踪、不交易。** 不加下单、连接券商或交易提醒类功能；定投只记账。
6. **改前端源码后要构建。** 后端提供的是 `frontend/dist/`，不跑 `npm run build`，页面看到的还是旧版本。
7. **常规部署只用一个 worker。** 缓存和限速等状态保存在进程内；多 worker 要用 `--allow-multi-worker` 显式开启，数据一致性由部署者负责。

## 端到端测试与截图基线

Playwright 使用本机安装的 Google Chrome（`channel: 'chrome'`）。像素截图对比只在 Linux 上执行，基线也只在 Linux 上生成；其它系统会跳过这些用例，也不要在其它系统上更新基线。

## 自动检查

向 `main` 提合并请求或推送到 `main` 时，CI 先判断改动范围，再按需运行后端（pytest、Ruff、Bandit）、前端（样式、类型检查、单元测试、构建）或文档检查。范围判定和本次触发的必需检查都通过后才能合入。按范围正常跳过的检查视为符合要求，失败或取消不能当作跳过。
