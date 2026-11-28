#!/bin/bash
# Fund Cockpit 一键安装
# 适用于 macOS / Linux / Ubuntu

# -e 任何命令失败立即退出;-u 引用未定义变量报错;-o pipefail 管道任一段失败整段失败
# 防止前几步静默失败后还继续往下做导致环境半成品(.venv 创建失败仍跑 pip install 这种)
set -euo pipefail

cd "$(dirname "$0")/.." || exit 1

echo "===================================="
echo "  Fund Cockpit 一键安装"
echo "  macOS / Linux / Ubuntu"
echo "===================================="
echo ""

if ! command -v python &> /dev/null; then
    if ! command -v python3 &> /dev/null; then
        echo "[错误] 未检测到 Python，请先安装 Python 3.10+"
        echo ""
        echo "Ubuntu/Debian:"
        echo "  sudo apt install python3"
        echo ""
        echo "macOS:"
        echo "  brew install python"
        exit 1
    fi
    PYTHON=python3
else
    PYTHON=python
fi

if ! command -v uv &> /dev/null; then
    echo "[错误] 未检测到 uv，请先安装 uv 后再运行安装脚本"
    exit 1
fi

echo "[1/4] 检测到 Python"
$PYTHON --version

echo "[2/4] 创建虚拟环境..."
# 优先 Python 3.14(与 requirements.lock / prod / CI 一致,本机没有时 uv 可自动下载);
# 不可用再退回本机 Python(此时下方按 lock 安装大概率失败并回退 requirements.txt)。
# --seed 让 venv 自带 pip:deploy.sh --backend 用 `python -m pip freeze` 留存回滚用依赖清单。
if ! uv venv --seed --python 3.14; then
    echo "[警告] 无法使用 Python 3.14 创建虚拟环境,改用本机 $($PYTHON --version 2>&1)"
    if ! uv venv --seed --python "$PYTHON"; then
        echo "[错误] 创建虚拟环境失败"
        exit 1
    fi
fi

if [ ! -f cert.pem ]; then
    echo "[3/4] 生成 SSL 证书..."
    # set -e 下 openssl 失败会直接退出,不能依赖 $? 后置判断;改 if ! 把失败收在条件位置不触发 set -e
    if ! openssl req -x509 -newkey rsa:2048 -keyout key.pem -out cert.pem -days 365 -nodes -subj "/CN=localhost" 2>/dev/null; then
        echo "[警告] OpenSSL 未安装或证书生成失败，将使用 HTTP 模式"
        echo ""
        echo "Ubuntu/Debian: sudo apt install openssl"
        echo "macOS:         brew install openssl"
    fi
else
    echo "[3/4] SSL 证书已存在"
fi

echo "[4/4] 安装依赖..."
# 优先按 requirements.lock 精确安装(带 hash,与 CI / prod 同版本,目标 Python 3.14);
# lock 与本机 Python 不兼容(如非 3.14)时回退版本范围 requirements.txt,并提示差异。
if [ -f requirements.lock ] && uv pip install --python .venv/bin/python --require-hashes -r requirements.lock --quiet; then
    echo "      已按 requirements.lock 安装"
else
    if [ -f requirements.lock ]; then
        echo "[警告] 按 requirements.lock 安装失败(本机 Python 可能不是 3.14),回退 requirements.txt;版本可能与 prod/CI 不同"
    fi
    if ! uv pip install --python .venv/bin/python -r requirements.txt --quiet; then
        echo "[错误] 依赖安装失败"
        exit 1
    fi
fi

echo ""
echo "===================================="
echo "  安装完成!"
echo "===================================="
echo ""
echo "启动服务:"
echo "  .venv/bin/python run_server.py start --background --ssl"
echo ""
echo "或运行:"
echo "  chmod +x scripts/start.sh && ./scripts/start.sh"
echo ""
